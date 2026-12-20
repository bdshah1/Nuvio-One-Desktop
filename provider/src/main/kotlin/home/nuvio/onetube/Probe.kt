package home.nuvio.onetube

import okhttp3.OkHttpClient
import okhttp3.Request
import java.nio.file.Files
import java.time.Duration

/** Headless, signed-out smoke probe. No URLs or credentials are emitted. */
fun main(args: Array<String>) {
    require(args.size == 1 && args[0].matches(Regex("[A-Za-z0-9_-]{11}")))
    val engine = OneTubeEngine(Files.createTempDirectory("onetube-probe"))
    val search = engine.search("probe/1", "Big Buck Bunny Blender")
    println("search cards=${search.items.size} continuation=${search.continuation != null}")
    engine.warmPlayback()
    val playback = try { engine.resolve(args[0], 1080) } catch (e: EngineException) {
        println("resolve status=${e.status} reason=${e.reason}"); throw e
    }
    println("resolved height=${playback.height} audio=${playback.audioUrl != null} captions=${playback.captions.size}")
    val http = OkHttpClient.Builder().followRedirects(false).callTimeout(Duration.ofSeconds(15)).build()
    for ((index, url) in listOfNotNull(playback.videoUrl, playback.audioUrl).withIndex()) {
        val request = Request.Builder().url(url).apply { playback.headers.forEach { (k, v) -> header(k, v) } }
            .header("Range", "bytes=0-65535").build()
        http.newCall(request).execute().use {
            val bytes = it.body?.byteStream()?.readNBytes(65536)?.size ?: 0
            println("track=$index status=${it.code} bytes=$bytes")
            check(it.isSuccessful && bytes > 0) { "media probe failed" }
        }
    }
}
