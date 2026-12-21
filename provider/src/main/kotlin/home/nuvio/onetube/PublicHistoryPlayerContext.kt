package home.nuvio.onetube

import com.google.gson.JsonParser
import com.liskovsoft.googlecommon.common.helpers.DefaultHeaders
import okhttp3.OkHttpClient
import okhttp3.Request
import java.io.IOException
import java.net.URI
import java.time.Duration

/** Fetch the timestamp declared by the current public TV player. No account
 * headers, cookies, tokens, signature solving or fallback player are involved. */
internal class PublicHistoryPlayerContext(
    private val client: OkHttpClient = OkHttpClient.Builder().followRedirects(false).followSslRedirects(false)
        .retryOnConnectionFailure(false).callTimeout(Duration.ofSeconds(5)).build(),
    private val now: () -> Long = System::currentTimeMillis,
) {
    private var cachedTimestamp: Int? = null
    private var expiresAt = 0L
    private var retryAfter = 0L

    @Synchronized fun signatureTimestamp(): Int {
        val current = now()
        cachedTimestamp?.takeIf { current < expiresAt }?.let { return it }
        if (current < retryAfter) throw timestampUnavailable()
        try {
            val page = text("https://www.youtube.com/tv", 4_000_000)
            val script = historyPlayerScript(page) ?: throw timestampUnavailable()
            val timestamp = declaredHistoryTimestamp(text(script.toString(), 16_000_000))
                ?: throw timestampUnavailable()
            cachedTimestamp = timestamp
            expiresAt = now() + 15 * 60_000L
            return timestamp
        } catch (e: EngineException) {
            retryAfter = now() + 30_000L
            throw e
        }
    }

    private fun text(url: String, limit: Int): String = try {
        val request = Request.Builder().url(url).header("User-Agent", DefaultHeaders.APP_USER_AGENT).build()
        client.newCall(request).execute().use { response ->
            if (!response.isSuccessful) throw timestampUnavailable()
            val bytes = response.body?.byteStream()?.readNBytes(limit + 1) ?: throw timestampUnavailable()
            if (bytes.size > limit) throw timestampUnavailable()
            bytes.decodeToString()
        }
    } catch (_: IOException) {
        throw timestampUnavailable()
    }
}

internal fun historyPlayerScript(html: String): URI? = runCatching {
    val values = Regex(""""player_url"\s*:\s*"([^"\r\n]{1,2048})"""")
        .findAll(html).map { JsonParser.parseString("\"${it.groupValues[1]}\"").asString }.distinct().take(2).toList()
    val value = values.singleOrNull() ?: return null
    val uri = URI("https://www.youtube.com/tv").resolve(value)
    uri.takeIf {
        it.scheme == "https" && it.host == "www.youtube.com" && it.port == -1 && it.userInfo == null &&
            it.query == null && it.fragment == null && it.rawPath == it.path && it.normalize() == it &&
            it.path.matches(Regex("/s/player/[A-Za-z0-9_-]+/[A-Za-z0-9._/-]+\\.js"))
    }
}.getOrNull()

/** The same declared field extracted by One's CommonExtractor. Downgraded
 * TV player contexts use the public web-format five-digit timestamp. */
internal fun declaredHistoryTimestamp(script: String): Int? =
    Regex("signatureTimestamp:(\\d+)").findAll(script).map { it.groupValues[1] }.distinct().take(2).toList()
        .singleOrNull()?.takeIf { it.matches(Regex("[1-9]\\d{4}")) }?.toIntOrNull()

private fun timestampUnavailable() = EngineException(503, "history_timestamp_unavailable")
