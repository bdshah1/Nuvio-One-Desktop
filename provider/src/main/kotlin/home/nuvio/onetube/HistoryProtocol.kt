package home.nuvio.onetube

import com.google.gson.JsonObject
import okhttp3.HttpUrl
import okhttp3.HttpUrl.Companion.toHttpUrlOrNull
import java.net.URI
import java.util.Locale

/** Source-derived parameters for the isolated TV account tracking transport. */
internal object HistoryProtocol {
    const val AUTH_PLAYER_URL = "https://www.youtube.com/youtubei/v1/player"
    const val DOWNGRADED_CLIENT_VERSION = "5.20260901"
    const val DOWNGRADED_USER_AGENT = "Mozilla/5.0 (DirectFB; Linux x86_64) Cobalt/4.13031-qa (unlike Gecko) Starboard/1"
    private const val PLAYBACK_PATH = "/api/stats/playback"
    private const val WATCHTIME_PATH = "/api/stats/watchtime"

    /** Parse only metadata from the exact selected, authenticated account's player response. */
    fun contextFromAuthenticatedPlayer(body: JsonObject, requestedVideo: String, nonce: String): HistoryTrackingContext? {
        if (!requestedVideo.matches(Regex("[A-Za-z0-9_-]{11}")) || !nonce.matches(Regex("[A-Za-z0-9_-]{16}"))) return null
        if (body.obj("playabilityStatus")?.text("status") != "OK") return null
        val details = body.obj("videoDetails") ?: return null
        val live = details.get("isLiveContent")
        if (details.text("videoId") != requestedVideo ||
            (live != null && (!live.isJsonPrimitive || !live.asJsonPrimitive.isBoolean || live.asBoolean))) return null
        val seconds = details.text("lengthSeconds")?.toLongOrNull() ?: details.number("lengthSeconds") ?: return null
        if (seconds !in 1..MAX_HISTORY_DURATION_MS / 1000L) return null
        val tracking = body.obj("playbackTracking") ?: return null
        // One Desktop extracts tracking fields from the authenticated watchtime
        // URL and constructs its own playback endpoint. If a playback URL is
        // also supplied, validate it instead of trusting a mismatched context.
        val playbackValue = tracking.obj("videostatsPlaybackUrl")?.text("baseUrl")
        val playback = if (playbackValue != null) checkedTrackingUrl(playbackValue, PLAYBACK_PATH, requestedVideo) ?: return null else null
        val watchtime = checkedTrackingUrl(tracking.obj("videostatsWatchtimeUrl")?.text("baseUrl"), WATCHTIME_PATH, requestedVideo)
            ?: return null
        fun field(name: String): String? {
            val value = watchtime.queryParameterValues(name).singleOrNull()?.takeIf { printableToken(it, 4096) } ?: return null
            val startValues = playback?.queryParameterValues(name).orEmpty()
            if (startValues.isNotEmpty() && startValues.singleOrNull() != value) return null
            return value
        }
        return HistoryTrackingContext(requestedVideo, nonce, seconds * 1000L, field("ei") ?: return null,
            field("vm") ?: return null, field("of") ?: return null)
    }

    /** TV_DOWNGRADED metadata request using the current publicly declared player timestamp. */
    fun playerBody(videoId: String, nonce: String, visitorData: String?, signatureTimestamp: Int): JsonObject {
        require(videoId.matches(Regex("[A-Za-z0-9_-]{11}")) && nonce.matches(Regex("[A-Za-z0-9_-]{16}")))
        require(signatureTimestamp in 10000..99999)
        val client = mutableMapOf("clientName" to "TVHTML5", "clientVersion" to DOWNGRADED_CLIENT_VERSION,
            "clientScreen" to "WATCH", "userAgent" to DOWNGRADED_USER_AGENT, "hl" to "en", "gl" to "US",
            "acceptLanguage" to "en", "acceptRegion" to "US", "utcOffsetMinutes" to "0")
        if (visitorData != null && printableToken(visitorData, 4096)) client["visitorData"] = visitorData
        // No age/safety override. Only a playable, authorized metadata response
        // qualifies; the public media resolver is independent.
        return jsonObject("context" to mapOf("client" to client), "videoId" to videoId, "cpn" to nonce,
            "playbackContext" to mapOf("contentPlaybackContext" to mapOf("signatureTimestamp" to signatureTimestamp)))
    }

    /** An explicit server denial suppresses further attempts for this grant. */
    fun explicitDenial(body: JsonObject): String? {
        val paused = listOf("watchHistoryPaused", "isWatchHistoryPaused", "historyDisabled").any { name ->
            body.get(name)?.takeIf { it.isJsonPrimitive && it.asJsonPrimitive.isBoolean }?.asBoolean == true
        }
        if (paused) return "history_paused"
        val error = body.obj("error")
        val status = error?.text("status") ?: body.text("status")
        return when (status?.uppercase(Locale.ROOT)) {
            "WATCH_HISTORY_PAUSED", "HISTORY_DISABLED" -> "history_paused"
            "PERMISSION_DENIED", "ACCESS_DENIED", "UNAUTHENTICATED" -> "history_google_denied"
            else -> null
        }
    }

    /** A player permission denial can be video-specific. Only an explicitly
     * account/history-scoped denial is sufficient to block the grant tracker. */
    fun explicitMetadataDenial(body: JsonObject): String? {
        if (explicitDenial(body) == "history_paused") return "history_paused"
        val error = body.obj("error")
        val status = error?.text("status") ?: body.text("status")
        val reason = error?.text("reason") ?: body.text("reason")
        val accountDenials = setOf("ACCOUNT_DISABLED", "ACCOUNT_SUSPENDED", "ACCOUNT_ACCESS_DENIED")
        return if (status?.uppercase(Locale.ROOT) in accountDenials || reason?.uppercase(Locale.ROOT) in accountDenials)
            "history_google_denied" else null
    }

    /** A locally constructed start-record request, never a response-provided URL. */
    fun playback(context: HistoryTrackingContext, startMs: Long): HttpUrl {
        require(startMs in 0..context.durationMs)
        return common(context, PLAYBACK_PATH).addQueryParameter("cmt", seconds(startMs)).build()
    }

    /** A single actual watched interval; intentionally no synthetic final=1 shortcut. */
    fun watchtime(context: HistoryTrackingContext, startMs: Long, endMs: Long): HttpUrl {
        require(startMs >= 0 && endMs > startMs && endMs <= context.durationMs)
        return common(context, WATCHTIME_PATH).addQueryParameter("st", seconds(startMs))
            .addQueryParameter("et", seconds(endMs)).addQueryParameter("cmt", seconds(endMs)).build()
    }

    /** Transport-level acknowledgement only. A 2xx/empty reply is not proof of history attribution. */
    fun acknowledged(status: Int, responseBytes: Int): Boolean = status in 200..299 && responseBytes in 0..65536

    private fun common(context: HistoryTrackingContext, path: String): HttpUrl.Builder =
        HttpUrl.Builder().scheme("https").host("www.youtube.com").encodedPath(path)
            .addQueryParameter("ns", "yt").addQueryParameter("ver", "2")
            .addQueryParameter("prettyPrint", "false")
            .addQueryParameter("docid", context.videoId).addQueryParameter("len", seconds(context.durationMs))
            .addQueryParameter("cpn", context.nonce).addQueryParameter("ei", context.eventId)
            .addQueryParameter("vm", context.visitorMonitoring).addQueryParameter("of", context.ofParam)

    private fun seconds(ms: Long) = String.format(Locale.ROOT, "%.3f", ms / 1000.0)

    private fun checkedTrackingUrl(value: String?, path: String, videoId: String): HttpUrl? = runCatching {
        if (value == null || value.length > 16_384) return null
        val uri = URI(value)
        if (uri.scheme != "https" || uri.host !in setOf("www.youtube.com", "s.youtube.com") || uri.userInfo != null ||
            uri.port != -1 || uri.fragment != null || uri.rawPath != path) return null
        val url = value.toHttpUrlOrNull() ?: return null
        val ids = url.queryParameterValues("docid")
        url.takeIf { ids.isEmpty() || ids.singleOrNull() == videoId }
    }.getOrNull()
}
