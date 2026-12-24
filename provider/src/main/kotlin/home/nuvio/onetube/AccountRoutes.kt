package home.nuvio.onetube

import com.google.gson.Gson
import com.google.gson.JsonArray
import com.google.gson.JsonElement
import com.google.gson.JsonObject
import com.google.gson.JsonParser
import com.sun.net.httpserver.HttpExchange
import com.sun.net.httpserver.HttpServer
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.RequestBody.Companion.toRequestBody
import java.time.Duration
import java.nio.file.Files
import java.nio.file.Path
import java.util.UUID
import java.util.concurrent.Semaphore

internal class AccountRoutes(
    private val service: AccountService,
    private val linkSync: Boolean,
    private val homeBase: String? = configuredHomeAccountBase(),
) {
    private val json = Gson()
    private val slots = Semaphore(4)
    private val historySlots = Semaphore(2)
    private val http = OkHttpClient.Builder().followRedirects(false).followSslRedirects(false)
        .retryOnConnectionFailure(false).callTimeout(Duration.ofSeconds(8)).build()

    companion object {
        fun configured(): AccountRoutes {
            val historyEnabled = System.getenv("ONETUBE_ACCOUNT_HISTORY_ENABLED") == "true"
            val historyVerifier = if (historyEnabled) runCatching {
                HttpHistoryMediaVerifier.fromKeyFile(Path.of(requireNotNull(System.getenv("ONETUBE_MEDIA_INTERNAL_KEY_FILE"))))
            }.getOrNull() else null
            val transport = if (System.getenv("ONETUBE_ACCOUNT_ENABLED") == "true") {
                val id = System.getenv("ONETUBE_TV_CLIENT_ID")
                val secret = System.getenv("ONETUBE_TV_CLIENT_SECRET")
                when {
                    id != null && secret != null && printableToken(id, 512) && printableToken(secret, 512) ->
                        GoogleTVAccountTransport({ DeviceConfig(id, secret) }, historyEnabled = historyEnabled)
                    id == null && secret == null && System.getenv("ONETUBE_TV_CONFIG_SOURCE") == "public-tv" ->
                        GoogleTVAccountTransport(PublicTVClientConfiguration()::fetch, historyEnabled = historyEnabled)
                    else -> null
                }
            } else null
            val storeEnabled = System.getenv("ONETUBE_ACCOUNT_STORE_ENABLED") == "true"
            val store = if (!storeEnabled) null else runCatching {
                val directory = Path.of(requireNotNull(System.getenv("ONETUBE_ACCOUNT_STORE_DIR"))).toAbsolutePath().normalize()
                val keyFile = Path.of(requireNotNull(System.getenv("ONETUBE_ACCOUNT_STORE_KEY_FILE"))).toRealPath()
                Files.createDirectories(directory)
                require(!keyFile.startsWith(directory.toRealPath()))
                val key = Files.newInputStream(keyFile).use { it.readNBytes(33) }
                try { EncryptedAccountStore(directory, key) } finally { key.fill(0) }
            }.getOrNull()
            return AccountRoutes(AccountService(transport.takeIf { !storeEnabled || store != null }, store,
                System.getenv("ONETUBE_ACCOUNT_WRITES_ENABLED") == "true",
                historyEnabled = historyEnabled, historyVerifier = historyVerifier),
                System.getenv("ONETUBE_ACCOUNT_LINK_SYNC_ENABLED") == "true")
        }
    }

    fun register(server: HttpServer) {
        server.createContext("/onetube/v1/account/") { exchange ->
            val action = exchange.requestURI.path.removePrefix("/onetube/v1/account/")
            val historyWork = action in setOf("history-start", "history-update")
            if (historyWork && !historySlots.tryAcquire()) {
                reply(exchange, 429, mapOf("error" to "history_busy"))
                exchange.close()
                return@createContext
            }
            if (!slots.tryAcquire()) {
                if (historyWork) historySlots.release()
                reply(exchange, 429, mapOf("error" to "account_busy"))
                exchange.close()
                return@createContext
            }
            try {
                if (exchange.requestMethod != "POST") throw EngineException(405, "method_not_allowed")
                if (action !in setOf("status", "begin", "poll", "select", "cancel", "disconnect", "home",
                        "history", "subscriptions", "channels", "playlists", "playlist", "related", "more",
                        "playlist-membership", "playlist-add", "playlist-remove",
                        "history-start", "history-update", "history-stop", "history-consent"))
                    throw EngineException(404, "unsupported_account_action")
                val bytes = exchange.requestBody.use { it.readNBytes(4097) }
                if (bytes.size > 4096) throw EngineException(413, "request_too_large")
                val body = runCatching { JsonParser.parseString(bytes.decodeToString()).asJsonObject }.getOrElse { throw EngineException(400, "invalid_request") }
                val profile = body.get("profile")?.takeIf { it.isJsonPrimitive && it.asJsonPrimitive.isNumber }
                    ?.asString?.toIntOrNull()?.takeIf { it in 1..6 } ?: throw EngineException(400, "invalid_profile")
                val profileId = body.requiredText("profileUuid", 36).let(::parseUuid) ?: throw EngineException(400, "invalid_profile")
                val home = HomeAccountRequest(exchange)
                val user = home.user()
                val userId = parseUuid(user.text("id")) ?: throw EngineException(401, "nuvio_authentication_required")
                val ownerKey = AccountOwnerKey(userId, profile, profileId)
                val proofOnly = action == "disconnect" || (action == "history-consent" && !historyConsentValue(body))
                val result = service.dispatchVerified(ownerKey, action, body,
                    { home.verify(user, profile, profileId, disconnect = proofOnly) },
                    if (linkSync && !proofOnly) home::publishLink else null)
                reply(exchange, 200, result)
            } catch (e: EngineException) {
                reply(exchange, e.status, mapOf("error" to e.reason))
            } catch (_: Exception) {
                reply(exchange, 502, mapOf("error" to "account_service_unavailable"))
            } finally {
                exchange.close()
                slots.release()
                if (historyWork) historySlots.release()
            }
        }
    }

    private fun reply(exchange: HttpExchange, status: Int, body: Any) {
        exchange.responseHeaders.set("Content-Type", "application/json; charset=utf-8")
        exchange.responseHeaders.set("Cache-Control", "private, no-store")
        exchange.responseHeaders.set("X-Content-Type-Options", "nosniff")
        val bytes = json.toJson(body).toByteArray(Charsets.UTF_8)
        exchange.sendResponseHeaders(status, bytes.size.toLong())
        exchange.responseBody.use { it.write(bytes) }
    }

    private inner class HomeAccountRequest(exchange: HttpExchange) {
        private val bearer = exchange.requestHeaders.getFirst("Authorization")?.takeIf { it.startsWith("Bearer ") && printableToken(it.removePrefix("Bearer "), 8192) }
            ?: throw EngineException(401, "nuvio_authentication_required")
        private val key = exchange.requestHeaders.getFirst("apikey")?.takeIf { printableToken(it, 8192) }
            ?: throw EngineException(401, "nuvio_authentication_required")

        private fun request(path: String, body: JsonObject? = null): JsonElement {
            val accountBase = homeBase ?: throw EngineException(503, "nuvio_account_unavailable")
            val builder = Request.Builder().url(accountBase + path).header("Authorization", bearer).header("apikey", key)
            if (body != null) builder.post(body.toString().toRequestBody("application/json".toMediaType()))
            return http.newCall(builder.build()).execute().use { response ->
                if (response.code in setOf(401, 403)) throw EngineException(401, "nuvio_authentication_required")
                if (!response.isSuccessful) throw EngineException(502, "nuvio_account_unavailable")
                val bytes = response.body?.byteStream()?.readNBytes(1_048_577) ?: throw EngineException(502, "nuvio_account_unavailable")
                if (bytes.size > 1_048_576) throw EngineException(502, "nuvio_account_unavailable")
                JsonParser.parseString(bytes.decodeToString())
            }
        }

        fun user(): JsonObject = request("/auth/v1/user").asJsonObject

        fun verify(user: JsonObject, slot: Int, profile: UUID, disconnect: Boolean = false): AccountOwner {
            val profiles = request("/rest/v1/rpc/sync_pull_profiles", JsonObject()).asJsonArray
            val owner = verifyAccountProfile(user, profiles, slot, profile, requireUnlocked = !disconnect)
            // Removing a private server credential does not expose profile data or
            // change shared metadata. A proven owner can disconnect a PIN profile
            // even if the linked-settings RPC is broken or unavailable.
            if (disconnect) return AccountOwner(owner, null, 0)
            val settings = request("/rest/v1/rpc/sync_pull_profile_settings_blob",
                jsonObject("p_profile_id" to slot, "p_platform" to "mobile")).asJsonArray
            // Re-read the slot binding after fetching its settings, since this RPC accepts a slot.
            val confirmedProfiles = request("/rest/v1/rpc/sync_pull_profiles", JsonObject()).asJsonArray
            if (verifyAccountProfile(user, confirmedProfiles, slot, profile) != owner)
                throw EngineException(403, "invalid_profile")
            return readAccountLink(owner, settings)
        }

        fun publishLink(owner: AccountOwner, identity: AccountIdentity): Long {
            val link = jsonObject("id" to identity.id, "name" to identity.name, "avatar" to identity.avatar).toString()
            try {
                val result = request("/rest/v1/rpc/sync_onetube_account_link", jsonObject(
                    "p_profile_id" to owner.key.slot, "p_profile_uuid" to owner.key.profile.toString(),
                    "p_expected_updated_at" to owner.linkRevision, "p_link" to link)).asJsonArray
                val row = result.singleOrNull()?.takeIf { it.isJsonObject }?.asJsonObject
                    ?: throw EngineException(502, "nuvio_account_unavailable")
                val applied = row.get("applied")?.takeIf { it.isJsonPrimitive && it.asJsonPrimitive.isBoolean }?.asBoolean == true
                val id = row.text("link")?.let(::parseLinkIdentity)
                if (!applied || id != identity.id) throw EngineException(409, "linked_identity_mismatch")
                return row.number("updated_at")?.takeIf { it >= owner.linkRevision } ?: throw EngineException(502, "nuvio_account_unavailable")
            } catch (_: Exception) {
                // Never blindly repeat a compare-and-set write. If the first
                // request committed despite a timeout, accept only the exact
                // verified selected identity found in a fresh authoritative read.
                val confirmed = runCatching { verify(user(), owner.key.slot, owner.key.profile) }.getOrNull()
                    ?: throw EngineException(503, "account_link_unverified")
                if (confirmed.key != owner.key) throw EngineException(403, "invalid_profile")
                if (confirmed.linkedId == identity.id && confirmed.linkRevision >= owner.linkRevision)
                    return confirmed.linkRevision
                if (confirmed.linkedId != null || confirmed.linkRevision > owner.linkRevision)
                    throw EngineException(409, "linked_identity_mismatch")
                throw EngineException(503, "account_link_unverified")
            }
        }
    }
}

internal fun historyConsentValue(args: JsonObject): Boolean = args.get("enabled")
    ?.takeIf { it.isJsonPrimitive && it.asJsonPrimitive.isBoolean }?.asBoolean
    ?: throw EngineException(400, "invalid_history_consent")

internal fun parseUuid(value: String?): UUID? = value?.let { runCatching { UUID.fromString(it).takeIf { uuid -> uuid.toString().equals(it, ignoreCase = true) } }.getOrNull() }

internal fun verifyAccountProfile(user: JsonObject, profiles: JsonArray, slot: Int, profile: UUID,
                                  requireUnlocked: Boolean = true): AccountOwnerKey {
    if (slot !in 1..6) throw EngineException(400, "invalid_profile")
    val id = parseUuid(user.text("id")) ?: throw EngineException(401, "nuvio_authentication_required")
    val row = profiles.mapNotNull { it.takeIf(JsonElement::isJsonObject)?.asJsonObject }.singleOrNull {
        (it.number("profile_index") ?: it.number("profileIndex")) == slot.toLong()
    } ?: throw EngineException(403, "invalid_profile")
    if (parseUuid(row.text("id")) != profile || parseUuid(row.text("user_id") ?: row.text("userId")) != id)
        throw EngineException(403, "invalid_profile")
    val flags = listOfNotNull(row.get("pin_enabled"), row.get("pinEnabled"))
    if (requireUnlocked && (flags.isEmpty() || flags.any { !it.isJsonPrimitive || !it.asJsonPrimitive.isBoolean || it.asBoolean }))
        throw EngineException(403, "profile_unlock_required")
    return AccountOwnerKey(id, slot, profile)
}

internal fun parseLinkIdentity(link: String): String? {
    if (link.isBlank()) return null
    val value = runCatching { JsonParser.parseString(link).asJsonObject.text("id") }.getOrNull()
        ?: throw EngineException(409, "linked_identity_unverified")
    if (value.startsWith("yt-page:") && validPageId(value.removePrefix("yt-page:"))) return value
    if (value.startsWith("yt-primary:subject_") && validSubject(value.removePrefix("yt-primary:subject_"))) return value
    if (value.matches(Regex("yt-primary:channel_UC[A-Za-z0-9_-]{22}"))) return value
    throw EngineException(409, "linked_identity_unverified")
}

internal fun readAccountLink(owner: AccountOwnerKey, rows: JsonArray): AccountOwner {
    if (rows.size() == 0) return AccountOwner(owner, null, 0)
    val row = rows.singleOrNull()?.takeIf { it.isJsonObject }?.asJsonObject ?: throw EngineException(502, "nuvio_account_unavailable")
    val raw = row.get("settings_json") ?: throw EngineException(502, "nuvio_account_unavailable")
    if (raw.isJsonNull) return AccountOwner(owner, null, 0)
    val settings = if (raw.isJsonObject) raw.asJsonObject
        else if (raw.isJsonPrimitive && raw.asJsonPrimitive.isString)
            runCatching { JsonParser.parseString(raw.asString).asJsonObject }.getOrElse { throw EngineException(502, "nuvio_account_unavailable") }
        else throw EngineException(502, "nuvio_account_unavailable")
    val features = settings.obj("features") ?: run {
        if (settings.has("features") && !settings.get("features").isJsonNull) throw EngineException(409, "linked_identity_unverified")
        return AccountOwner(owner, null, 0)
    }
    val link = features.text("youtube_account_link")
    if (features.has("youtube_account_link") && link == null && !features.get("youtube_account_link").isJsonNull)
        throw EngineException(409, "linked_identity_unverified")
    val revision = if (features.has("youtube_account_link_updated_at") && !features.get("youtube_account_link_updated_at").isJsonNull)
        features.number("youtube_account_link_updated_at")?.takeIf { it >= 0 } ?: throw EngineException(409, "linked_identity_unverified")
        else 0
    return AccountOwner(owner, link?.let(::parseLinkIdentity), revision)
}
