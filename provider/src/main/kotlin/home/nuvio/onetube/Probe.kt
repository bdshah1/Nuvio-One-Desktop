package home.nuvio.onetube

import okhttp3.OkHttpClient
import okhttp3.Request
import java.nio.file.Files
import java.nio.file.Path
import java.time.Duration
import java.util.concurrent.CompletableFuture
import java.util.concurrent.TimeUnit

/** Headless, signed-out smoke probe. No URLs or credentials are emitted. */
fun main(args: Array<String>) {
    require(args.size in 1..2 && args[0].matches(Regex("[A-Za-z0-9_-]{11}")))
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
    args.getOrNull(1)?.let { executable ->
        val ffmpeg = Path.of(executable).toAbsolutePath()
        check(Files.isRegularFile(ffmpeg)) { "FFmpeg executable is missing" }
        check(playback.height != null) { "Decode qualification requires a seekable video" }
        verifyDecode(ffmpeg, playback, startSeconds = 0, durationSeconds = 30)
        verifyDecode(ffmpeg, playback, startSeconds = 60, durationSeconds = 10)
    }
}

/** Decode both tracks from the same resolved URLs; never print URLs or FFmpeg diagnostics. */
private fun verifyDecode(ffmpeg: Path, playback: Playback, startSeconds: Int, durationSeconds: Int) {
    val headers = playback.headers.entries.joinToString(separator = "", transform = { "${it.key}: ${it.value}\r\n" })
    val command = mutableListOf(ffmpeg.toString(), "-hide_banner", "-loglevel", "error", "-nostdin", "-xerror", "-nostats", "-progress", "pipe:1")
    for (url in listOfNotNull(playback.videoUrl, playback.audioUrl)) {
        command += listOf("-protocol_whitelist", "https,tls,tcp,crypto", "-rw_timeout", "15000000",
            "-headers", headers, "-ss", startSeconds.toString(), "-i", url)
    }
    command += listOf("-map", "0:v:0", "-map", if (playback.audioUrl != null) "1:a:0" else "0:a:0",
        "-t", durationSeconds.toString(), "-abort_on", "empty_output_stream", "-f", "null", "-")
    val started = System.nanoTime()
    val process = ProcessBuilder(command).redirectError(ProcessBuilder.Redirect.DISCARD).start()
    val output = CompletableFuture.supplyAsync { process.inputStream.bufferedReader().use { it.readLines() } }
    val completed = process.waitFor(75, TimeUnit.SECONDS)
    if (!completed) {
        process.destroyForcibly()
        process.waitFor(5, TimeUnit.SECONDS)
        error("Media decode timed out")
    }
    val progress = output.get(5, TimeUnit.SECONDS)
    val frameCount = progress.mapNotNull { it.substringAfter("frame=", "").trim().toIntOrNull() }.maxOrNull() ?: 0
    val micros = progress.mapNotNull { it.substringAfter("out_time_us=", "").trim().toLongOrNull() }.maxOrNull() ?: 0L
    println("decode start=${startSeconds}s requested=${durationSeconds}s exit=${process.exitValue()} frames=$frameCount mediaMs=${micros / 1000} wallMs=${TimeUnit.NANOSECONDS.toMillis(System.nanoTime() - started)}")
    check(process.exitValue() == 0 && frameCount > 0 && micros >= (durationSeconds - 1L) * 1_000_000) {
        "Media did not decode for the requested duration"
    }
}
