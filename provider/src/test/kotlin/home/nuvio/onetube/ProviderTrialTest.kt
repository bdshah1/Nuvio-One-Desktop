package home.nuvio.onetube

import okhttp3.OkHttpClient
import okhttp3.Request
import org.junit.jupiter.api.Test
import org.junit.jupiter.api.Timeout
import java.nio.file.Files
import java.util.concurrent.TimeUnit
import kotlin.test.assertEquals
import kotlin.test.assertNotNull
import kotlin.test.assertTrue

class ProviderTrialTest {
    @Test
    @Timeout(value = 240, unit = TimeUnit.SECONDS)
    fun browseAndResolvePublicVodWithRanges() {
        val engine = OneTubeEngine(Files.createTempDirectory("onetube-provider-test"))
        val page = engine.search("fixture/1", "Big Buck Bunny Blender")
        assertTrue(page.items.any { it.kind == "VIDEO" && !it.videoId.isNullOrBlank() })
        println("search cards=${page.items.size}; paginated=${page.continuation != null}")
        val playback = engine.resolve("aqz-KE-bpKQ", 1080)
        assertEquals("aqz-KE-bpKQ", playback.videoId)
        assertNotNull(playback.audioUrl)
        println("height=${playback.height}; qualities=${playback.qualityHeights.size}; captions=${playback.captions.size}")
        val http = OkHttpClient.Builder().followRedirects(false).build()
        listOf(playback.videoUrl, playback.audioUrl).forEachIndexed { index, url ->
            val total = fetchRange(http, url!!, playback.headers, 0L, 65_535L)
            assertTrue(total > 131_072)
            val from = total / 2
            assertEquals(total, fetchRange(http, url, playback.headers, from, from + 65_535))
            assertEquals(total, fetchRange(http, url, playback.headers, total - 65_536, total - 1))
            println("track=$index successful start/mid/end range; totalBytes=$total")
        }
    }

    private fun fetchRange(http: OkHttpClient, url: String, headers: Map<String, String>, start: Long, end: Long): Long {
        val request = Request.Builder().url(url).apply { headers.forEach { (k, v) -> header(k, v) } }
            .header("Range", "bytes=$start-$end").build()
        return http.newCall(request).execute().use {
            assertEquals(206, it.code)
            val range = assertNotNull(it.header("Content-Range"))
            assertTrue(range.startsWith("bytes $start-$end/"))
            val bytes = assertNotNull(it.body).byteStream().readNBytes(((end - start) + 2).toInt())
            assertEquals(end - start + 1, bytes.size.toLong())
            range.substringAfterLast('/').toLong()
        }
    }
}
