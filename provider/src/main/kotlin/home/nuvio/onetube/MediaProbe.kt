package home.nuvio.onetube

import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.Response
import java.io.IOException
import java.util.concurrent.TimeUnit

/** Validate the media representation using small, complete start/middle/end reads. */
internal class MediaProbe(
    private val http: OkHttpClient = OkHttpClient.Builder()
        .followRedirects(false).followSslRedirects(false).retryOnConnectionFailure(false)
        .connectTimeout(5, TimeUnit.SECONDS).readTimeout(5, TimeUnit.SECONDS).build(),
    private val allowedUrl: (String) -> Boolean = ::isMediaUrl,
) {
    private data class RangeRead(val url: String, val total: Long, val etag: String?)
    private val contentRange = Regex("bytes ([0-9]+)-([0-9]+)/([0-9]+)")
    private val chunk = 4_096L

    fun verifyVod(url: String, headers: Map<String, String>, deadline: Long): String? {
        val first = range(url, headers, 0, chunk - 1, deadline) ?: return null
        if (first.total <= chunk) return first.url
        val middle = first.total / 2
        val next = range(first.url, headers, middle, (middle + chunk - 1).coerceAtMost(first.total - 1), deadline) ?: return null
        if (!sameRepresentation(first, next)) return null
        val tail = range(next.url, headers, (first.total - chunk).coerceAtLeast(0), first.total - 1, deadline) ?: return null
        return tail.url.takeIf { sameRepresentation(next, tail) }
    }

    fun verifyManifest(url: String, headers: Map<String, String>, deadline: Long): String? = request(url, headers, null, deadline) { response ->
        if (response.code != 200) return@request null
        val bytes = response.body?.byteStream()?.readNBytes(1_048_577) ?: return@request null
        if (bytes.size > 1_048_576) return@request null
        val lines = bytes.decodeToString().lineSequence()
        if (lines.firstOrNull()?.trim() != "#EXTM3U") return@request null
        val mediaLines = lines.drop(1).map(String::trim).filter { it.isNotEmpty() && !it.startsWith('#') }.toList()
        response.request.url.toString().takeIf {
            mediaLines.isNotEmpty() && mediaLines.all { line -> response.request.url.resolve(line)?.toString()?.let(allowedUrl) == true }
        }
    }

    private fun sameRepresentation(a: RangeRead, b: RangeRead) = a.total == b.total && a.etag == b.etag

    private fun range(url: String, headers: Map<String, String>, start: Long, end: Long, deadline: Long): RangeRead? =
        request(url, headers, "bytes=$start-$end", deadline) { response ->
            if (response.code != 206) return@request null
            val values = response.header("Content-Range")?.let { contentRange.matchEntire(it) }?.groupValues ?: return@request null
            val actualStart = values[1].toLongOrNull() ?: return@request null
            val actualEnd = values[2].toLongOrNull() ?: return@request null
            val total = values[3].toLongOrNull() ?: return@request null
            if (total <= start || actualStart != start || actualEnd != end.coerceAtMost(total - 1)) return@request null
            val expected = (actualEnd - start + 1).toInt()
            if (expected !in 1..chunk.toInt()) return@request null
            val contentType = response.header("Content-Type").orEmpty().substringBefore(';').trim().lowercase()
            if (contentType.isNotBlank() && !contentType.startsWith("video/") && !contentType.startsWith("audio/") && contentType != "application/octet-stream") return@request null
            if (response.header("Content-Encoding")?.equals("identity", ignoreCase = true) == false) return@request null
            val bytes = response.body?.byteStream()?.readNBytes(expected + 1) ?: return@request null
            if (bytes.size != expected) return@request null
            RangeRead(response.request.url.toString(), total, response.header("ETag")?.takeUnless { it.startsWith("W/") })
        }

    private fun <T> request(url: String, headers: Map<String, String>, range: String?, deadline: Long, decode: (Response) -> T?): T? {
        var next = url
        repeat(4) { hop ->
            if (!allowedUrl(next)) return null
            if (deadline <= System.nanoTime()) throw EngineException(503, "media_timeout")
            val request = Request.Builder().url(next).apply {
                headers.forEach { (key, value) -> header(key, value) }
                header("Accept-Encoding", "identity")
                range?.let { header("Range", it) }
            }.build()
            val call = http.newCall(request)
            call.timeout().deadlineNanoTime(deadline)
            try {
                call.execute().use { response ->
                    when (response.code) {
                        401, 403 -> throw EngineException(422, "media_denied")
                        404, 410 -> throw EngineException(422, "media_unavailable")
                        429 -> throw EngineException(429, "upstream_rate_limited")
                        301, 302, 303, 307, 308 -> {
                            if (hop == 3) return null
                            next = response.header("Location")?.let { response.request.url.resolve(it)?.toString() } ?: return null
                        }
                        else -> return decode(response)
                    }
                }
            } catch (_: IOException) {
                throw EngineException(503, "media_transport_failed")
            }
        }
        return null
    }
}
