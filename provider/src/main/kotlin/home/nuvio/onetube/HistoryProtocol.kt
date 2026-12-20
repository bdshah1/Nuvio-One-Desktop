package home.nuvio.onetube

import com.google.gson.JsonObject
import okhttp3.HttpUrl
import okhttp3.HttpUrl.Companion.toHttpUrlOrNull
import java.net.URI
import java.util.Locale

/**
 * Offline, source-derived request/response recipe for a future qualified transport.
 * These helpers have no network client and the real TV account transport does not
 * invoke them. A valid HTTP response would still not establish Google history credit.
 */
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
        val playback = checkedTrackingUrl(tracking.obj("videostatsPlaybackUrl")?.text("baseUrl"), PLAYBACK_PATH, requestedVideo)
            ?: return null
        val watchtime = checkedTrackingUrl(tracking.obj("videostatsWatchtimeUrl")?.text("baseUrl"), WATCHTIME_PATH, requestedVideo)
            ?: return null
        fun field(name: String): String? {
            val value = watchtime.queryParameterValues(name).singleOrNull()?.takeIf { printableToken(it, 4096) } ?: return null
            val startValues = playback.queryParameterValues(name)
            if (startValues.isNotEmpty() && startValues.singleOrNull() != value) return null
            return value
        }
        return HistoryTrackingContext(requestedVideo, nonce, seconds * 1000L, field("ei") ?: return null,
            field("vm") ?: return null, field("of") ?: return null)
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
