package home.nuvio.onetube

import com.sun.net.httpserver.HttpExchange
import com.sun.net.httpserver.HttpServer
import okhttp3.OkHttpClient
import org.junit.jupiter.api.Test
import java.net.InetSocketAddress
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicInteger
import java.util.concurrent.CopyOnWriteArrayList
import kotlin.test.assertEquals
import kotlin.test.assertFailsWith
import kotlin.test.assertNull
import kotlin.test.assertTrue

class MediaProbeTest {
    private val length = 32_768L
    private val expectedHeaders = mapOf("User-Agent" to "FixtureOne", "Referer" to "https://www.youtube.com/")
    private val ranges = Regex("bytes=([0-9]+)-([0-9]+)")

    @Test
    fun validatesStartMiddleTailAndAllowedRedirect() = withServer { root, server ->
        val seen = CopyOnWriteArrayList<String>()
        server.createContext("/redirect") { h ->
            h.responseHeaders.add("Location", "/media")
            h.sendResponseHeaders(302, -1)
            h.close()
        }
        server.createContext("/media") { h ->
            assertEquals("FixtureOne", h.requestHeaders.getFirst("User-Agent"))
            assertEquals("https://www.youtube.com/", h.requestHeaders.getFirst("Referer"))
            seen += h.requestHeaders.getFirst("Range")
            replyRange(h)
        }
        assertEquals("$root/media", probe(root).verifyVod("$root/redirect", expectedHeaders, deadline()))
        assertEquals(listOf("bytes=0-4095", "bytes=16384-20479", "bytes=28672-32767"), seen)
    }

    @Test
    fun stopsOnMidFileDenialWithoutRetrying() = withServer { root, server ->
        val calls = AtomicInteger()
        server.createContext("/media") { h ->
            if (calls.incrementAndGet() == 1) replyRange(h) else {
                h.sendResponseHeaders(403, -1)
                h.close()
            }
        }
        val e = assertFailsWith<EngineException> { probe(root).verifyVod("$root/media", expectedHeaders, deadline()) }
        assertEquals("media_denied", e.reason)
        assertEquals(422, e.status)
        assertEquals(2, calls.get())
    }

    @Test
    fun rejectsWrongContentRangeAndChangedRepresentation() = withServer { root, server ->
        val calls = AtomicInteger()
        server.createContext("/wrong") { h -> replyRange(h, wrongRange = true) }
        server.createContext("/different") { h -> replyRange(h, etag = if (calls.incrementAndGet() == 1) "\"a\"" else "\"b\"") }
        assertNull(probe(root).verifyVod("$root/wrong", expectedHeaders, deadline()))
        assertNull(probe(root).verifyVod("$root/different", expectedHeaders, deadline()))
        assertEquals(2, calls.get())
    }

    @Test
    fun rejectsUnsafeRedirectAndExhaustedDeadline() = withServer { root, server ->
        server.createContext("/foreign") { h ->
            h.responseHeaders.add("Location", "https://unapproved.invalid/media")
            h.sendResponseHeaders(302, -1)
            h.close()
        }
        assertNull(probe(root).verifyVod("$root/foreign", expectedHeaders, deadline()))
        val expired = assertFailsWith<EngineException> { probe(root).verifyVod("$root/foreign", expectedHeaders, System.nanoTime() - 1) }
        assertEquals("media_timeout", expired.reason)
    }

    @Test
    fun cancelsSlowMediaReadAtItsDeadline() = withServer { root, server ->
        server.createContext("/slow") { h ->
            Thread.sleep(1_500L)
            runCatching { replyRange(h) }
            h.close()
        }
        val started = System.nanoTime()
        val e = assertFailsWith<EngineException> {
            probe(root).verifyVod("$root/slow", expectedHeaders, started + TimeUnit.MILLISECONDS.toNanos(200))
        }
        assertEquals("media_transport_failed", e.reason)
        assertTrue(TimeUnit.NANOSECONDS.toMillis(System.nanoTime() - started) < 1_200)
    }

    @Test
    fun validatesHlsManifestAndSignedExpiry() = withServer { root, server ->
        server.createContext("/playlist") { h ->
            val body = "#EXTM3U\n#EXTINF:4,\n/media\n".toByteArray()
            h.sendResponseHeaders(200, body.size.toLong())
            h.responseBody.use { it.write(body) }
        }
        server.createContext("/foreignPlaylist") { h ->
            val body = "#EXTM3U\n#EXTINF:4,\nhttps://unapproved.invalid/media\n".toByteArray()
            h.sendResponseHeaders(200, body.size.toLong())
            h.responseBody.use { it.write(body) }
        }
        assertEquals("$root/playlist", probe(root).verifyManifest("$root/playlist", expectedHeaders, deadline()))
        assertNull(probe(root).verifyManifest("$root/foreignPlaylist", expectedHeaders, deadline()))
        assertEquals(1_800_000_000_000L, mediaExpiryMs("https://rr.googlevideo.com/videoplayback?expire=1800000000"))
        assertEquals(1_800_000_000_000L, mediaExpiryMs("https://rr.googlevideo.com/expire/1800000000/live.m3u8"))
        assertNull(mediaExpiryMs("https://rr.googlevideo.com/videoplayback?expire=invalid"))
    }

    private fun replyRange(h: HttpExchange, wrongRange: Boolean = false, etag: String = "\"fixture\"") {
        val (start, end) = ranges.matchEntire(h.requestHeaders.getFirst("Range"))!!.destructured
        val first = start.toLong()
        val last = end.toLong().coerceAtMost(length - 1)
        val bytes = ByteArray((last - first + 1).toInt()) { 4 }
        h.responseHeaders.add("Content-Range", "bytes ${if (wrongRange) first + 1 else first}-$last/$length")
        h.responseHeaders.add("Content-Type", "video/mp4")
        h.responseHeaders.add("ETag", etag)
        h.sendResponseHeaders(206, bytes.size.toLong())
        h.responseBody.use { it.write(bytes) }
    }

    private fun deadline() = System.nanoTime() + TimeUnit.SECONDS.toNanos(5)

    private fun probe(root: String) = MediaProbe(
        OkHttpClient.Builder().followRedirects(false).followSslRedirects(false).build(),
        allowedUrl = { it.startsWith("$root/") },
    )

    private fun withServer(action: (String, HttpServer) -> Unit) {
        val server = HttpServer.create(InetSocketAddress("127.0.0.1", 0), 8)
        server.start()
        try { action("http://127.0.0.1:${server.address.port}", server) }
        finally { server.stop(0) }
    }
}
