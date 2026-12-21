package home.nuvio.onetube

import com.google.gson.Gson
import com.google.gson.JsonElement
import com.google.gson.JsonObject
import com.google.gson.JsonParser
import com.liskovsoft.googlecommon.common.helpers.DefaultHeaders
import okhttp3.FormBody
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.RequestBody.Companion.toRequestBody
import java.io.IOException
import java.net.URI
import java.time.Duration
import java.util.Base64

internal fun JsonObject.obj(name: String): JsonObject? = get(name)?.takeIf { it.isJsonObject }?.asJsonObject
internal fun JsonObject.array(name: String): List<JsonObject> = get(name)?.takeIf { it.isJsonArray }?.asJsonArray
    ?.mapNotNull { it.takeIf(JsonElement::isJsonObject)?.asJsonObject }.orEmpty()
internal fun JsonObject.text(name: String): String? = get(name)?.takeIf { it.isJsonPrimitive && it.asJsonPrimitive.isString }?.asString
internal fun JsonObject.number(name: String): Long? = get(name)?.takeIf { it.isJsonPrimitive && it.asJsonPrimitive.isNumber }
    ?.let { runCatching { it.asLong }.getOrNull() }

internal fun JsonObject.requiredText(name: String, max: Int): String = text(name)?.takeIf { it.isNotBlank() && it.length <= max }
    ?: throw EngineException(400, "invalid_request")

internal fun jsonObject(vararg values: Pair<String, Any?>): JsonObject = Gson().toJsonTree(mapOf(*values)).asJsonObject

internal data class DeviceConfig(val clientId: String, val clientSecret: String) {
    override fun toString() = "DeviceConfig(redacted)"
}

internal data class DeviceChallenge(val deviceCode: String, val userCode: String, val verificationUrl: String,
                                    val expiresAt: Long, val intervalMs: Long) {
    override fun toString() = "DeviceChallenge(redacted)"
}

internal data class AccountTokens(val access: String, val refresh: String?, val expiresAt: Long, val subject: String?,
                                  val configuration: DeviceConfig) {
    override fun toString() = "AccountTokens(redacted)"
}

internal data class AccountIdentity(val id: String, val name: String, val avatar: String?, val channelPageId: String?)
internal data class TokenPoll(val outcome: String, val tokens: AccountTokens? = null)
internal data class PlaylistMembership(val playlistId: String, val title: String, val selected: Boolean)

internal interface TVAccountTransport {
    fun begin(): DeviceChallenge
    fun poll(deviceCode: String): TokenPoll
    fun refresh(refreshToken: String, configuration: DeviceConfig): AccountTokens
    fun accounts(tokens: AccountTokens): List<AccountIdentity>
    fun browse(tokens: AccountTokens, identity: AccountIdentity, browseId: String?, continuation: String?, guide: Boolean = false, visitorData: String? = null): JsonObject
    fun related(tokens: AccountTokens, identity: AccountIdentity, videoId: String?, continuation: String?, visitorData: String?): JsonObject =
        throw EngineException(503, "youtube_related_unavailable")
    fun playlistMembership(tokens: AccountTokens, identity: AccountIdentity, videoId: String): List<PlaylistMembership> =
        throw EngineException(503, "playlist_management_unavailable")
    fun setPlaylistMembership(tokens: AccountTokens, identity: AccountIdentity, videoId: String, playlistId: String, selected: Boolean): Unit =
        throw EngineException(503, "playlist_management_unavailable")
    val historyTrackingAvailable: Boolean get() = false
    fun historyPermission(tokens: AccountTokens, identity: AccountIdentity): HistoryPermission = HistoryPermission.UNKNOWN
    fun prepareHistory(tokens: AccountTokens, identity: AccountIdentity, videoId: String, nonce: String, visitorData: String? = null): HistoryTrackingContext? = null
    fun beginHistory(tokens: AccountTokens, identity: AccountIdentity, context: HistoryTrackingContext, startMs: Long): Unit =
        throw EngineException(503, "history_tracking_unavailable")
    fun reportHistory(tokens: AccountTokens, identity: AccountIdentity, context: HistoryTrackingContext, startMs: Long, endMs: Long): Unit =
        throw EngineException(503, "history_tracking_unavailable")
}

/** Bounded, credential-isolated TV session requests. Fixed HTTPS URLs, no redirects, cookies, or logging. */
internal class GoogleTVAccountTransport(
    private val configuration: () -> DeviceConfig,
    private val now: () -> Long = System::currentTimeMillis,
    private val historyEnabled: Boolean = false,
    historyClient: OkHttpClient? = null,
    private val historyTimestamp: () -> Int = PublicHistoryPlayerContext()::signatureTimestamp,
) : TVAccountTransport {
    companion object {
        private const val TV_NAME = "TVHTML5"
        private const val TV_VERSION = "7.20260707.07.00"
        private const val TV_USER_AGENT = "Mozilla/5.0 (ChromiumStylePlatform) Cobalt/25.lts.30.1034943-gold (unlike Gecko), Unknown_TV_Unknown_0/Unknown (Unknown, Unknown)"
        private const val SCOPE = "openid http://gdata.youtube.com https://www.googleapis.com/auth/youtube-paid-content https://www.googleapis.com/auth/youtube"
        private const val DEVICE_ENDPOINT = "https://oauth2.googleapis.com/device/code"
        private const val TOKEN_ENDPOINT = "https://oauth2.googleapis.com/token"
        private const val INFO_ENDPOINT = "https://oauth2.googleapis.com/tokeninfo"
        private const val ACCOUNTS_ENDPOINT = "https://www.youtube.com/youtubei/v1/account/accounts_list"
        private const val TV_BASE = "https://youtubei.googleapis.com/youtubei/v1/"
        private const val MAX_BODY = 2_000_000
    }

    private val http = OkHttpClient.Builder().followRedirects(false).followSslRedirects(false)
        .retryOnConnectionFailure(false).callTimeout(Duration.ofSeconds(15)).build()
    private val historyHttp = (historyClient ?: http).newBuilder().followRedirects(false).followSslRedirects(false)
        .retryOnConnectionFailure(false).callTimeout(Duration.ofSeconds(8)).build()
    private val config by lazy { configuration() }

    private data class HttpResult(val code: Int, val body: JsonObject)

    override val historyTrackingAvailable: Boolean get() = historyEnabled

    override fun historyPermission(tokens: AccountTokens, identity: AccountIdentity): HistoryPermission {
        // One has no remote paused-history read. The explicit profile consent
        // and media proof control whether this adapter may attempt actual
        // playback reporting; Google retains control of its own history setting.
        return if (historyEnabled) HistoryPermission.ALLOWED else HistoryPermission.UNKNOWN
    }

    override fun prepareHistory(tokens: AccountTokens, identity: AccountIdentity, videoId: String, nonce: String,
                                visitorData: String?): HistoryTrackingContext? {
        if (!historyEnabled) throw EngineException(403, "history_reporting_disabled")
        val body = HistoryProtocol.playerBody(videoId, nonce, visitorData, historyTimestamp())
        val request = historyRequest(HistoryProtocol.AUTH_PLAYER_URL + "?prettyPrint=false", tokens, identity, visitorData)
            .header("X-YouTube-Client-Name", "7")
            .header("X-YouTube-Client-Version", HistoryProtocol.DOWNGRADED_CLIENT_VERSION)
            .post(body.toString().toRequestBody("application/json".toMediaType())).build()
        val result = execute(request, historyHttp)
        if (result.code == 401 || result.body.obj("error")?.text("status") == "UNAUTHENTICATED")
            throw EngineException(401, "youtube_reauthorize") // metadata read only; one scoped refresh is safe
        HistoryProtocol.explicitMetadataDenial(result.body)?.let { throw EngineException(403, it) }
        // A generic player/metadata 403 may be specific to this video or
        // client shape. It is not a grant-wide stats/account denial.
        if (result.code == 403) return null
        requireSuccess(result)
        val context = HistoryProtocol.contextFromAuthenticatedPlayer(result.body, videoId, nonce) ?: return null
        val confirmedVisitor = result.body.obj("responseContext")?.text("visitorData")?.takeIf { printableToken(it, 4096) }
        return context.copy(identityId = identity.id, channelPageId = identity.channelPageId,
            visitorData = confirmedVisitor ?: visitorData)
    }

    override fun beginHistory(tokens: AccountTokens, identity: AccountIdentity, context: HistoryTrackingContext, startMs: Long) =
        sendHistory(HistoryProtocol.playback(context, startMs).toString(), tokens, identity, context)

    override fun reportHistory(tokens: AccountTokens, identity: AccountIdentity, context: HistoryTrackingContext, startMs: Long, endMs: Long) =
        sendHistory(HistoryProtocol.watchtime(context, startMs, endMs).toString(), tokens, identity, context)

    private fun historyRequest(url: String, tokens: AccountTokens, identity: AccountIdentity, visitorData: String?): Request.Builder {
        if (!historyEnabled) throw EngineException(403, "history_reporting_disabled")
        val target = URI(url)
        if (target.scheme != "https" || target.host != "www.youtube.com" || target.port != -1 ||
            target.userInfo != null || target.fragment != null ||
            target.path !in setOf("/youtubei/v1/player", "/api/stats/playback", "/api/stats/watchtime"))
            throw EngineException(502, "history_tracking_unavailable")
        if (!printableToken(tokens.access, 16384)) throw EngineException(401, "youtube_reauthorize")
        if (identity.channelPageId != null && (!validPageId(identity.channelPageId) || identity.id != "yt-page:${identity.channelPageId}"))
            throw EngineException(403, "history_google_denied")
        if (identity.channelPageId == null && identity.id != "yt-primary:subject_${tokens.subject}")
            throw EngineException(403, "history_google_denied")
        // One's player request uses the selected TV player client, while its
        // TrackingApi uses the shared app headers. Keep those request roles
        // consistent with the existing engine rather than conflating them.
        val userAgent = if (target.path == "/youtubei/v1/player") HistoryProtocol.DOWNGRADED_USER_AGENT
            else DefaultHeaders.APP_USER_AGENT
        val builder = Request.Builder().url(url).header("Authorization", "Bearer ${tokens.access}")
            .header("User-Agent", userAgent)
            .header("Referer", "https://www.youtube.com/tv")
        identity.channelPageId?.let { builder.header("X-Goog-Pageid", it) }
        visitorData?.takeIf { printableToken(it, 4096) }?.let { builder.header("X-Goog-Visitor-Id", it) }
        return builder
    }

    private fun sendHistory(url: String, tokens: AccountTokens, identity: AccountIdentity, context: HistoryTrackingContext) {
        if (context.identityId != identity.id || context.channelPageId != identity.channelPageId)
            throw EngineException(403, "history_google_denied")
        val request = historyRequest(url, tokens, identity, context.visitorData).get().build()
        try {
            historyHttp.newCall(request).execute().use { response ->
                if (response.code == 401) throw EngineException(401, "youtube_reauthorize")
                if (response.code == 403) throw EngineException(403, "history_google_denied")
                val bytes = response.body?.byteStream()?.readNBytes(65_537) ?: byteArrayOf()
                if (!HistoryProtocol.acknowledged(response.code, bytes.size))
                    throw EngineException(502, "history_update_unverified")
                // Stats normally returns an empty 2xx response. Only an
                // explicit structured denial is interpreted, never a claim of credit.
                if (bytes.isNotEmpty()) runCatching { JsonParser.parseString(bytes.decodeToString()).asJsonObject }.getOrNull()?.let { body ->
                    HistoryProtocol.explicitDenial(body)?.let { throw EngineException(403, it) }
                    if (body.obj("error") != null) throw EngineException(502, "history_update_unverified")
                }
            }
        } catch (_: IOException) { throw EngineException(503, "history_update_unverified") }
    }

    override fun begin(): DeviceChallenge {
        val result = form(DEVICE_ENDPOINT, mapOf("client_id" to config.clientId, "client_secret" to config.clientSecret, "scope" to SCOPE))
        requireSuccess(result)
        val data = result.body
        val device = data.text("device_code")?.takeIf { printableToken(it, 2048) } ?: unavailable()
        val user = data.text("user_code")?.takeIf { it.matches(Regex("[A-Za-z0-9-]{1,64}")) } ?: unavailable()
        val url = data.text("verification_url") ?: data.text("verification_uri") ?: unavailable()
        if (!validActivationUrl(url)) unavailable()
        val expiry = data.number("expires_in")?.takeIf { it in 1..3600 } ?: unavailable()
        val interval = maxOf(5L, data.number("interval") ?: 5L)
        if (interval >= expiry) unavailable()
        return DeviceChallenge(device, user, url, now() + expiry * 1000, interval * 1000)
    }

    override fun poll(deviceCode: String): TokenPoll {
        val result = form(TOKEN_ENDPOINT, mapOf("code" to deviceCode, "client_id" to config.clientId,
            "client_secret" to config.clientSecret, "grant_type" to "http://oauth.net/grant_type/device/1.0"))
        if (result.code == 429 || result.code in 500..599) return TokenPoll("retry")
        val error = result.body.text("error")
        when (error) {
            "authorization_pending" -> return TokenPoll("pending")
            "slow_down" -> return TokenPoll("slow_down")
            "access_denied" -> return TokenPoll("denied")
            "expired_token" -> return TokenPoll("expired")
            null -> Unit
            else -> unavailable()
        }
        requireSuccess(result)
        val tokens = parseTokens(result.body, checkPrimary = true, config)
        if (tokens.refresh == null) unavailable()
        return TokenPoll("authorized", tokens)
    }

    override fun refresh(refreshToken: String, configuration: DeviceConfig): AccountTokens {
        // Refresh must use the exact application configuration that issued the grant,
        // even when the public TV application's credentials have since rotated.
        val result = form(TOKEN_ENDPOINT, mapOf("refresh_token" to refreshToken, "client_id" to configuration.clientId,
            "client_secret" to configuration.clientSecret, "grant_type" to "refresh_token"))
        when (result.body.text("error")) {
            "invalid_grant" -> throw EngineException(401, "youtube_grant_revoked")
            "invalid_client", "unauthorized_client" -> throw EngineException(503, "youtube_client_unavailable")
        }
        requireSuccess(result)
        return parseTokens(result.body, checkPrimary = false, configuration)
    }

    override fun accounts(tokens: AccountTokens): List<AccountIdentity> {
        val body = jsonObject("context" to context(), "accountReadMask" to mapOf("returnOwner" to true,
            "returnBrandAccounts" to true, "returnPersonaAccounts" to false))
        val result = post(ACCOUNTS_ENDPOINT, body, tokens.access, null, tv = false)
        requireSuccess(result)
        return parseAccountIdentities(result.body, tokens.subject).takeIf { it.isNotEmpty() } ?: unavailable()
    }

    override fun browse(tokens: AccountTokens, identity: AccountIdentity, browseId: String?, continuation: String?, guide: Boolean, visitorData: String?): JsonObject {
        val body = jsonObject("context" to context())
        if (visitorData != null) body.addProperty("visitorData", visitorData)
        if (continuation != null) body.addProperty("continuation", continuation)
        else if (browseId != null) body.addProperty("browseId", browseId)
        val result = post(TV_BASE + if (guide) "guide" else "browse", body, tokens.access, identity.channelPageId,
            tv = true, visitorData = visitorData)
        return browseResult(result)
    }

    override fun related(tokens: AccountTokens, identity: AccountIdentity, videoId: String?, continuation: String?, visitorData: String?): JsonObject {
        val body = jsonObject("context" to context())
        if (videoId != null) body.addProperty("videoId", videoId)
        if (continuation != null) body.addProperty("continuation", continuation)
        if (visitorData != null) body.addProperty("visitorData", visitorData)
        return browseResult(post(TV_BASE + "next", body, tokens.access, identity.channelPageId, tv = true, visitorData = visitorData))
    }

    private fun browseResult(result: HttpResult): JsonObject {
        requireSuccess(result)
        result.body.obj("error")?.let {
            val code = it.number("code")
            if (code == 401L) throw EngineException(401, "youtube_reauthorize")
            if (code == 403L) throw EngineException(403, "youtube_denied")
            unavailable()
        }
        return result.body
    }

    override fun playlistMembership(tokens: AccountTokens, identity: AccountIdentity, videoId: String): List<PlaylistMembership> {
        val body = jsonObject("context" to context(), "videoIds" to listOf(videoId))
        val result = post(TV_BASE + "playlist/get_add_to_playlist", body, tokens.access, identity.channelPageId, tv = true)
        requireSuccess(result)
        return parsePlaylistMembership(result.body)
    }

    override fun setPlaylistMembership(tokens: AccountTokens, identity: AccountIdentity, videoId: String, playlistId: String, selected: Boolean) {
        // These exact TV mutation actions match the One Desktop PlaylistApiHelper.
        // The caller checks membership before and after this single upstream attempt.
        val action = if (selected) mapOf("addedVideoId" to videoId, "action" to "ACTION_ADD_VIDEO")
            else mapOf("removedVideoId" to videoId, "action" to "ACTION_REMOVE_VIDEO_BY_VIDEO_ID")
        val body = jsonObject("context" to context(), "playlistId" to playlistId, "actions" to listOf(action))
        val result = post(TV_BASE + "browse/edit_playlist", body, tokens.access, identity.channelPageId, tv = true)
        requireSuccess(result)
        if (result.body.obj("error") != null) unavailable()
    }

    private fun context(): Map<String, Any> = mapOf("client" to
        mapOf("hl" to "en", "gl" to "US", "clientName" to TV_NAME, "clientVersion" to TV_VERSION))

    private fun parseTokens(data: JsonObject, checkPrimary: Boolean, configuration: DeviceConfig): AccountTokens {
        val access = data.text("access_token")?.takeIf { printableToken(it, 16384) } ?: unavailable()
        val refresh = data.text("refresh_token")?.apply { if (!printableToken(this, 16384)) unavailable() }
        val expiry = data.number("expires_in")?.takeIf { it in 1..86400 } ?: unavailable()
        if (!data.text("token_type").equals("Bearer", ignoreCase = true)) unavailable()
        if (data.text("scope")?.split(" ")?.contains("https://www.googleapis.com/auth/youtube") == false)
            throw EngineException(401, "youtube_reauthorize")
        var subject = directSubject(data.text("id_token"), configuration.clientId, now())
        if (checkPrimary && subject == null) {
            // A failed optional token-info lookup must not cause another attempt
            // to redeem an already consumed device code. Brand identities remain
            // available; a primary identity still requires a verified subject.
            val info = runCatching { form(INFO_ENDPOINT, mapOf("access_token" to access)) }.getOrNull()
            if (info?.code == 200 && (info.body.text("aud") ?: info.body.text("audience")) == configuration.clientId)
                subject = (info.body.text("sub") ?: info.body.text("user_id"))?.takeIf(::validSubject)
        }
        return AccountTokens(access, refresh, now() + expiry * 1000, subject, configuration)
    }

    private fun post(url: String, body: JsonObject, access: String, pageId: String?, tv: Boolean, visitorData: String? = null): HttpResult {
        val request = Request.Builder().url(url).header("Authorization", "Bearer $access")
            .post(body.toString().toRequestBody("application/json".toMediaType()))
        if (tv) request.header("X-YouTube-Client-Name", "7")
            .header("X-YouTube-Client-Version", TV_VERSION).header("User-Agent", TV_USER_AGENT)
        if (pageId != null) request.header("X-Goog-Pageid", pageId)
        if (visitorData != null && printableToken(visitorData, 4096)) request.header("X-Goog-Visitor-Id", visitorData)
        return execute(request.build())
    }

    private fun form(url: String, fields: Map<String, String>): HttpResult {
        val body = FormBody.Builder().apply { fields.forEach { (key, value) -> add(key, value) } }.build()
        return execute(Request.Builder().url(url).post(body).build())
    }

    private fun execute(request: Request, client: OkHttpClient = http): HttpResult = try {
        client.newCall(request).execute().use { response ->
            if (response.code in 300..399) unavailable()
            if (response.code == 429 || response.code in 500..599) return@use HttpResult(response.code, JsonObject())
            val bytes = response.body?.byteStream()?.readNBytes(MAX_BODY + 1) ?: unavailable()
            if (bytes.size > MAX_BODY) unavailable()
            val body = runCatching { JsonParser.parseString(bytes.decodeToString()).asJsonObject }.getOrElse {
                if (response.code == 401 || response.code == 403) JsonObject() else unavailable()
            }
            HttpResult(response.code, body)
        }
    } catch (_: IOException) { throw EngineException(503, "youtube_temporarily_unavailable") }

    private fun requireSuccess(result: HttpResult) {
        when (result.code) {
            in 200..299 -> Unit
            401 -> throw EngineException(401, "youtube_reauthorize")
            403 -> throw EngineException(403, "youtube_denied")
            429 -> throw EngineException(429, "youtube_rate_limited")
            in 500..599 -> throw EngineException(503, "youtube_temporarily_unavailable")
            else -> unavailable()
        }
    }
}

/** The same public TV application configuration locator used by the native iOS provider. */
internal class PublicTVClientConfiguration {
    private val client = OkHttpClient.Builder().followRedirects(false).followSslRedirects(false)
        .retryOnConnectionFailure(false).callTimeout(Duration.ofSeconds(15)).build()

    private var retryAfter = 0L

    @Synchronized fun fetch(): DeviceConfig {
        if (System.currentTimeMillis() < retryAfter) throw EngineException(503, "youtube_temporarily_unavailable")
        try { return locate() }
        catch (e: EngineException) { retryAfter = System.currentTimeMillis() + 30_000L; throw e }
    }

    private fun locate(): DeviceConfig {
        val page = URI("https://www.youtube.com/tv")
        val html = text(Request.Builder().url(page.toString()).header("User-Agent",
            "Mozilla/5.0 (SMART-TV; Linux; Tizen 5.0) AppleWebKit/537.36 (KHTML, like Gecko) SamsungBrowser/2.1 Chrome/56.0.2924.0 TV Safari/537.36").build(), 4_000_000)
        val script = tvConfigurationScript(page, html) ?: unavailable()
        val source = text(Request.Builder().url(script.toString()).build(), 16_000_000)
        return parseTVClientConfiguration(source) ?: unavailable()
    }

    private fun text(request: Request, limit: Int): String = try {
        client.newCall(request).execute().use { response ->
            if (!response.isSuccessful) unavailable()
            val bytes = response.body?.byteStream()?.readNBytes(limit + 1) ?: unavailable()
            if (bytes.size > limit) unavailable()
            bytes.decodeToString()
        }
    } catch (_: IOException) { throw EngineException(503, "youtube_temporarily_unavailable") }
}

internal fun tvConfigurationScript(page: URI, html: String): URI? = runCatching {
    val tag = Regex("""<script\b[^>]{0,2048}>""", RegexOption.IGNORE_CASE).findAll(html).firstOrNull {
        Regex("""\sid\s*=\s*["']base-js["']""", RegexOption.IGNORE_CASE).containsMatchIn(it.value)
    }?.value ?: return null
    val path = Regex("""\ssrc\s*=\s*["']([^"']+)["']""", RegexOption.IGNORE_CASE).find(tag)?.groupValues?.get(1)
        ?: return null
    val uri = page.resolve(path)
    uri.takeIf { it.scheme == "https" && it.host == "www.youtube.com" && it.userInfo == null && it.port == -1 &&
        it.fragment == null && (it.path.startsWith("/s/player/") || it.path.startsWith("/s/_/kabuki/_/js/")) }
}.getOrNull()

internal fun parseTVClientConfiguration(source: String): DeviceConfig? {
    val match = Regex("""["']?\bclientId["']?\s*:\s*["']([-\w]+\.apps\.googleusercontent\.com)["']\s*,\s*["']?[$\w]+["']?\s*:\s*["']([-\w]+)["']""").find(source) ?: return null
    val id = match.groupValues[1]
    val secret = match.groupValues[2]
    return DeviceConfig(id, secret).takeIf { printableToken(id, 512) && printableToken(secret, 512) }
}

internal fun unavailable(): Nothing = throw EngineException(502, "youtube_unavailable")
internal fun printableToken(value: String, max: Int) = value.length in 1..max && value.all { it.code in 33..126 }
internal fun validSubject(value: String) = value.length in 1..109 && value.all { it in '0'..'9' }
internal fun validPageId(value: String) = value.matches(Regex("[A-Za-z0-9_-]{1,109}")) && value != "primary"

/** The ID token comes directly from Google's TLS token endpoint, never browser input. */
internal fun directSubject(token: String?, audience: String, now: Long): String? = runCatching {
    if (token == null || token.length > 32768) return null
    val parts = token.split('.')
    if (parts.size != 3 || parts[2].isBlank()) return null
    fun decode(s: String) = JsonParser.parseString(Base64.getUrlDecoder().decode(s).decodeToString()).asJsonObject
    val header = decode(parts[0])
    val claims = decode(parts[1])
    if (header.text("alg") != "RS256" || claims.text("iss") !in setOf("https://accounts.google.com", "accounts.google.com") ||
        claims.text("aud") != audience || (claims.has("azp") && claims.text("azp") != audience) ||
        (claims.number("exp") ?: 0) <= now / 1000 || (claims.number("iat") ?: Long.MAX_VALUE) > now / 1000 + 60) return null
    claims.text("sub")?.takeIf(::validSubject)
}.getOrNull()

internal fun validActivationUrl(value: String): Boolean = runCatching {
    val uri = URI(value)
    uri.scheme == "https" && uri.userInfo == null && uri.port == -1 && uri.query == null && uri.fragment == null &&
        ((uri.host in setOf("yt.be", "www.youtube.com", "youtube.com") && uri.path == "/activate") ||
            (uri.host in setOf("www.google.com", "google.com") && uri.path == "/device"))
}.getOrDefault(false)

internal fun safeAccountThumbnail(value: String?): String? = runCatching {
    val normalized = value?.let { if (it.startsWith("//")) "https:$it" else it } ?: return null
    if (normalized.length > 1024) return null
    val uri = URI(normalized)
    val host = uri.host.orEmpty()
    normalized.takeIf { uri.scheme == "https" && uri.port == -1 && uri.userInfo == null &&
        (host == "ytimg.com" || host.endsWith(".ytimg.com") || host == "googleusercontent.com" || host.endsWith(".googleusercontent.com") || host == "ggpht.com" || host.endsWith(".ggpht.com")) }
}.getOrNull()

internal fun parseAccountIdentities(data: JsonObject, subject: String?): List<AccountIdentity> {
    val sections = data.array("contents").flatMap { it.obj("accountSectionListRenderer")?.array("contents").orEmpty() }
    val accounts = sections.flatMap { it.obj("accountItemSectionRenderer")?.array("contents").orEmpty() }
    return accounts.mapNotNull { wrapper ->
        val item = wrapper.obj("accountItem") ?: return@mapNotNull null
        val label = item.obj("accountName") ?: return@mapNotNull null
        val name = (label.text("simpleText") ?: label.array("runs").joinToString("") { it.text("text").orEmpty() }).trim()
        if (name.isBlank()) return@mapNotNull null
        val endpoints = item.obj("serviceEndpoint")?.obj("selectActiveIdentityEndpoint")?.array("supportedTokens").orEmpty()
        val pageEntries = endpoints.mapNotNull { it.obj("pageIdToken") }
        if (pageEntries.size > 1) return@mapNotNull null
        val page = pageEntries.firstOrNull()?.text("pageId")
        if (pageEntries.isNotEmpty() && (page == null || !validPageId(page))) return@mapNotNull null
        val identityId = if (page != null) "yt-page:$page" else "yt-primary:subject_" + (subject?.takeIf(::validSubject) ?: return@mapNotNull null)
        val avatar = item.obj("accountPhoto")?.array("thumbnails")?.lastOrNull()?.text("url")
        AccountIdentity(identityId, name.take(250), safeAccountThumbnail(avatar), page)
    }.groupBy { it.id }.values.mapNotNull { it.singleOrNull() }.take(30)
}

/** The membership renderer and field names are from the existing One Desktop playlist service. */
internal fun parsePlaylistMembership(data: JsonObject): List<PlaylistMembership> {
    val renderers = data.array("contents").mapNotNull { it.obj("addToPlaylistRenderer") }
    val renderer = renderers.singleOrNull() ?: throw EngineException(502, "playlist_membership_unavailable")
    val entries = renderer.get("playlists")?.takeIf { it.isJsonArray } ?: throw EngineException(502, "playlist_membership_unavailable")
    return entries.asJsonArray.mapNotNull { entry ->
        val option = entry.takeIf { it.isJsonObject }?.asJsonObject?.obj("playlistAddToOptionRenderer") ?: return@mapNotNull null
        val id = option.text("playlistId")?.takeIf { it.matches(Regex("[A-Za-z0-9_-]{1,100}")) } ?: return@mapNotNull null
        val title = option.obj("title")?.let { it.text("simpleText") ?: it.array("runs").joinToString("") { run -> run.text("text").orEmpty() } }
            ?.trim()?.take(250)?.takeIf { it.isNotEmpty() } ?: return@mapNotNull null
        val selected = when (option.text("containsSelectedVideos")) {
            "ALL" -> true
            "NONE" -> false
            else -> return@mapNotNull null
        }
        PlaylistMembership(id, title, selected)
    }.groupBy { it.playlistId }.values.mapNotNull { it.singleOrNull() }.take(250)
}
