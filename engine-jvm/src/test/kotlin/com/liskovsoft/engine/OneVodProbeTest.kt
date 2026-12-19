package com.liskovsoft.engine

import com.liskovsoft.sharedutils.platform.EngineContext
import com.liskovsoft.sharedutils.platform.EnginePlatform
import com.liskovsoft.sharedutils.prefs.GlobalPreferences
import com.liskovsoft.youtubeapi.service.YouTubeServiceManager
import org.junit.jupiter.api.Test
import org.junit.jupiter.api.Timeout
import java.nio.file.Files
import java.util.concurrent.TimeUnit
import kotlin.test.assertNotNull
import kotlin.test.assertTrue
import okhttp3.OkHttpClient
import okhttp3.Request

class OneVodProbeTest {
    @Test
    @Timeout(value = 180, unit = TimeUnit.SECONDS)
    fun knownPublicVod() {
        val root = Files.createTempDirectory("nuvio-one-vod")
        EnginePlatform.configure(root.resolve("files"), root.resolve("cache"))
        GlobalPreferences.instance(EngineContext.get())
        val info = assertNotNull(YouTubeServiceManager.instance().mediaItemService.getFormatInfo("aqz-KE-bpKQ"), "No format info returned")
        println("playable=${!info.isUnplayable} adaptive=${info.adaptiveFormats?.size ?: 0} combined=${info.urlFormats?.size ?: 0} hls=${!info.hlsManifestUrl.isNullOrBlank()}")
        val candidates=info.adaptiveFormats.orEmpty().filter { !it.url.isNullOrBlank() }
        val video=candidates.filter { it.mimeType?.startsWith("video/") == true }.maxByOrNull { it.height }
        val audio=candidates.firstOrNull { it.mimeType?.startsWith("audio/") == true }
        val urls=listOfNotNull(video?.url, audio?.url).ifEmpty { listOfNotNull(info.hlsManifestUrl,info.urlFormats?.firstOrNull()?.url) }
        assertTrue(urls.isNotEmpty(), "No playable stream URLs")
        val ua=info.clientInfo?.userAgent ?: "Mozilla/5.0"
        val client=OkHttpClient()
        urls.take(2).forEachIndexed { index,url ->
            val req=Request.Builder().url(url).header("User-Agent",ua).header("Referer","https://www.youtube.com/").header("Range","bytes=0-65535").build()
            client.newCall(req).execute().use { response ->
                println("stream=$index status=${response.code} length=${response.body?.contentLength()}")
                assertTrue(response.isSuccessful)
                assertTrue((response.body?.byteStream()?.readNBytes(1024)?.size ?: 0) > 0)
            }
        }
    }
}
