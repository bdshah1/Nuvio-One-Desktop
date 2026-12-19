package home.nuvio.onetube

import com.liskovsoft.mediaserviceinterfaces.data.MediaFormat
import com.liskovsoft.mediaserviceinterfaces.data.MediaGroup
import com.liskovsoft.mediaserviceinterfaces.data.MediaItem
import com.liskovsoft.mediaserviceinterfaces.ServiceManager
import com.liskovsoft.sharedutils.platform.EngineContext
import com.liskovsoft.sharedutils.platform.EnginePlatform
import com.liskovsoft.sharedutils.prefs.GlobalPreferences
import com.liskovsoft.youtubeapi.innertube.utils.selectedCaptionFormat
import com.liskovsoft.youtubeapi.service.YouTubeServiceManager
import com.liskovsoft.youtubeapi.videoinfo.models.CaptionTrack.CaptionFormat
import java.nio.file.Path
import java.time.Duration
import java.util.UUID
import okhttp3.OkHttpClient
import okhttp3.Request

// Adapted from the One M YtItem and One Desktop YouTubeEngine at the reviewed engine tree.
data class VideoCard(
    val kind: String,
    val videoId: String?,
    val playlistId: String?,
    val channelId: String?,
    val title: String,
    val author: String?,
    val thumbnail: String?,
    val badge: String?,
    val isLive: Boolean,
    val isShorts: Boolean,
)

data class Page(val items: List<VideoCard>, val continuation: String? = null)
data class Caption(val url: String, val language: String, val name: String?)
data class Segment(val startMs: Long, val endMs: Long, val category: String)
data class Playback(
    val videoId: String,
    val videoUrl: String,
    val audioUrl: String?,
    val headers: Map<String, String>,
    val captions: List<Caption>,
    val height: Int?,
    val qualityHeights: List<Int>,
)

class EngineException(val status: Int) : RuntimeException()

class OneTubeEngine(stateDir: Path) {
    private data class Continuation(val owner: String, val group: MediaGroup, val expires: Long)
    private val pageTokens = LinkedHashMap<String, Continuation>()
    private val manager: ServiceManager
    private val mediaProbe = OkHttpClient.Builder().followRedirects(false).callTimeout(Duration.ofSeconds(8)).build()

    init {
        EnginePlatform.configure(stateDir.resolve("files"), stateDir.resolve("cache"))
        GlobalPreferences.instance(EngineContext.get())
        selectedCaptionFormat = CaptionFormat.VTT
        manager = YouTubeServiceManager.instance()
    }

    // The upstream engine is a singleton. All calls go through the server's single resolver slot.
    fun search(owner: String, query: String) = page(owner, manager.contentService.getSearch(query).orEmpty())
    fun playlist(owner: String, id: String) = page(owner, listOfNotNull(manager.contentService.getPlaylist(id)))
    fun related(owner: String, id: String) = page(owner, manager.mediaItemService.getMetadata(id)?.suggestions.orEmpty())
    fun suggestions(query: String): List<String> = manager.contentService.getSearchTags(query).orEmpty().take(12)

    fun more(owner: String, token: String): Page {
        val entry = pageTokens[token]?.takeIf { it.owner == owner && it.expires > System.currentTimeMillis() }
            ?: throw EngineException(404)
        val next = page(owner, listOfNotNull(manager.contentService.continueGroup(entry.group)))
        pageTokens.remove(token)
        return next
    }

    private fun page(owner: String, groups: List<MediaGroup>): Page {
        val cards = groups.flatMap { it.mediaItems.orEmpty() }.mapNotNull(::toCard)
            .distinctBy { it.videoId ?: it.playlistId ?: it.channelId }.take(100)
        val now = System.currentTimeMillis()
        pageTokens.entries.removeIf { it.value.expires <= now }
        val next = groups.firstOrNull { !it.nextPageKey.isNullOrBlank() }?.let { group ->
            while (pageTokens.size >= 128) pageTokens.remove(pageTokens.keys.first())
            UUID.randomUUID().toString().also { pageTokens[it] = Continuation(owner, group, now + 300_000) }
        }
        return Page(cards, next)
    }

    private fun toCard(item: MediaItem): VideoCard? {
        val kind = when {
            !item.videoId.isNullOrBlank() && item.type != MediaItem.TYPE_PLAYLIST -> "VIDEO"
            item.type == MediaItem.TYPE_PLAYLIST && !item.playlistId.isNullOrBlank() -> "PLAYLIST"
            else -> return null
        }
        return VideoCard(kind, item.videoId, item.playlistId, item.channelId, item.title.orEmpty(),
            item.author, item.cardImageUrl, item.badgeText, item.isLive, item.isShorts)
    }

    fun resolve(id: String, maxHeight: Int): Playback {
        val info = manager.mediaItemService.getFormatInfo(id) ?: throw EngineException(503)
        if (info.isUnplayable) throw EngineException(422)
        val headers = mapOf(
            "User-Agent" to (info.clientInfo?.userAgent ?: "Mozilla/5.0"),
            "Referer" to "https://www.youtube.com/",
        )
        val formats = info.adaptiveFormats.orEmpty().filter { isMediaUrl(it.url) && !it.isOtf && !it.isDrc }
        val videos = formats.filter { it.mimeType.orEmpty().startsWith("video/") }
        val audios = formats.filter { it.mimeType.orEmpty().startsWith("audio/") }
        val preferredVideos = videos.filter { it.height in 1..maxHeight }.sortedWith(
            compareByDescending<MediaFormat> { it.mimeType.orEmpty().contains("avc1") }.thenByDescending { it.height }
        )
        val preferredAudios = audios.sortedWith(
            compareByDescending<MediaFormat> { it.mimeType.orEmpty().contains("mp4a") }.thenByDescending { it.bitrate?.toLongOrNull() ?: 0 }
        )
        val captions = info.subtitles.orEmpty().mapNotNull { subtitle ->
            subtitle.baseUrl?.takeIf(::isCaptionUrl)?.let { Caption(it, subtitle.languageCode ?: "und", subtitle.name) }
        }.take(40)
        if (info.isLive && isMediaUrl(info.hlsManifestUrl) && probe(info.hlsManifestUrl, headers, manifest = true)) {
            return Playback(id, info.hlsManifestUrl, null, headers, captions, null, emptyList())
        }
        // Prefer compatible tracks and verify ordinary media delivery before handing signed URLs to the player.
        // Bound probes to a small number and return a clear unavailable response on upstream denial.
        val preferredVideo = preferredVideos.distinctBy { it.mimeType.orEmpty().substringBefore(';') }
            .take(2).firstOrNull { probe(it.url, headers) }
        val preferredAudio = if (preferredVideo != null) preferredAudios.distinctBy { it.mimeType.orEmpty().substringBefore(';') }
            .take(2).firstOrNull { probe(it.url, headers) } else null
        if (preferredVideo != null && preferredAudio != null) {
            return Playback(id, preferredVideo.url, preferredAudio.url, headers, captions, preferredVideo.height,
                videos.map(MediaFormat::getHeight).filter { it in 1..2160 }.distinct().sortedDescending())
        }
        val combined = info.urlFormats.orEmpty().filter { isMediaUrl(it.url) && it.height in 1..maxHeight }
            .maxByOrNull { it.height }
        if (combined != null && probe(combined.url, headers)) return Playback(id, combined.url, null, headers, captions, combined.height, emptyList())
        if (isMediaUrl(info.hlsManifestUrl) && probe(info.hlsManifestUrl, headers, manifest = true)) return Playback(id, info.hlsManifestUrl, null, headers, captions, null, emptyList())
        throw EngineException(503)
    }

    private fun probe(url: String, headers: Map<String, String>, manifest: Boolean = false): Boolean = runCatching {
        val request = Request.Builder().url(url).apply {
            headers.forEach { (key, value) -> header(key, value) }
            if (!manifest) header("Range", "bytes=0-65535")
        }.build()
        mediaProbe.newCall(request).execute().use { response ->
            if (manifest) response.isSuccessful && response.body?.byteStream()?.readNBytes(8)?.decodeToString()?.startsWith("#EXTM3U") == true
            else response.code == 206 && response.body?.byteStream()?.readNBytes(1024)?.size == 1024
        }
    }.getOrDefault(false)

    fun segments(id: String): List<Segment> = manager.mediaItemService.getSponsorSegments(id).orEmpty()
        .filter { it.action == "skip" && it.startMs >= 0 && it.endMs > it.startMs }
        .map { Segment(it.startMs, it.endMs, it.category) }.take(100)
}

private fun strictHttpsHost(value: String?, allowed: (String) -> Boolean): Boolean = runCatching {
    val uri = java.net.URI(value ?: return false)
    uri.scheme == "https" && uri.userInfo == null && (uri.port == -1 || uri.port == 443) &&
        uri.host?.lowercase()?.let(allowed) == true
}.getOrDefault(false)

private fun isMediaUrl(value: String?) = strictHttpsHost(value) { it == "googlevideo.com" || it.endsWith(".googlevideo.com") }
private fun isCaptionUrl(value: String?) = strictHttpsHost(value) { it == "www.youtube.com" || it == "youtube.com" }
