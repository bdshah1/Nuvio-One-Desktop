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
import com.liskovsoft.youtubeapi.videoinfo.V2.VideoInfoService
import com.liskovsoft.googlecommon.common.helpers.RetrofitHelper.PublicPlaybackException
import com.liskovsoft.googlecommon.common.helpers.RetrofitHelper
import com.liskovsoft.youtubeapi.app.AppService
import java.nio.file.Path
import java.util.UUID
import java.util.concurrent.TimeUnit
import okhttp3.HttpUrl.Companion.toHttpUrlOrNull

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
    val isUpcoming: Boolean = false,
)

data class FeedRow(val title: String, val items: List<VideoCard>, val continuation: String? = null)
data class Page(val items: List<VideoCard>, val continuation: String? = null, val rows: List<FeedRow> = emptyList())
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
    val expiresAtEpochMs: Long? = null,
)

class EngineException(val status: Int, val reason: String = "unavailable") : RuntimeException(reason)

class OneTubeEngine(stateDir: Path) {
    private data class Continuation(val owner: String, val group: MediaGroup, val expires: Long)
    private data class CachedFeed(val groups: List<MediaGroup>, val expires: Long)
    private val pageTokens = LinkedHashMap<String, Continuation>()
    private val publicFeeds = mutableMapOf<String, CachedFeed>()
    private val manager: ServiceManager
    private val mediaProbe = MediaProbe()

    init {
        EnginePlatform.configure(stateDir.resolve("files"), stateDir.resolve("cache"))
        GlobalPreferences.instance(EngineContext.get())
        selectedCaptionFormat = CaptionFormat.VTT
        manager = YouTubeServiceManager.instance()
    }

    // The upstream engine is a singleton. All calls go through the server's single resolver slot.
    fun home(owner: String) = page(owner, cachedFeed("home") { manager.contentService.homeObserve.blockingFirst(emptyList()) }, grouped = true)
    fun feed(owner: String, section: String): Page {
        val content = manager.contentService
        val groups = cachedFeed(section) { when (section) {
            "live" -> content.liveObserve.blockingFirst(emptyList())
            "music" -> content.musicObserve.filter { rows -> rows.any { !it?.mediaItems.isNullOrEmpty() } }.blockingFirst(emptyList())
            "gaming" -> content.gamingObserve.blockingFirst(emptyList())
            "news" -> content.newsObserve.blockingFirst(emptyList())
            "sports" -> content.sportsObserve.blockingFirst(emptyList())
            "shorts" -> listOfNotNull(content.shortsObserve.blockingFirst())
            else -> throw EngineException(400)
        }.filterNotNull() }
        return page(owner, groups, grouped = section != "shorts")
    }

    // Only fixed signed-out feed categories are cached. Each caller receives its own
    // continuation token, and Google account data is never held by this engine.
    private fun cachedFeed(section: String, load: () -> List<MediaGroup>): List<MediaGroup> {
        val now = System.currentTimeMillis()
        publicFeeds[section]?.takeIf { it.expires > now }?.let { return it.groups }
        return load().also { publicFeeds[section] = CachedFeed(it, System.currentTimeMillis() + 60_000L) }
    }
    fun channel(owner: String, id: String) = page(owner, manager.contentService.getChannelObserve(id).blockingFirst(emptyList()), grouped = true)
    fun search(owner: String, query: String) = page(owner, manager.contentService.getSearch(query).orEmpty())
    fun playlist(owner: String, id: String) = page(owner, listOfNotNull(manager.contentService.getPlaylist(id)))
    fun related(owner: String, id: String) = page(owner, manager.mediaItemService.getMetadata(id)?.suggestions.orEmpty())
    fun suggestions(query: String): List<String> = manager.contentService.getSearchTags(query).orEmpty().take(12)

    /** Preload the existing player's public metadata, as Desktop does, on the serialized worker. */
    fun warmPlayback() {
        val started = System.nanoTime()
        try {
            RetrofitHelper.withPublicPlaybackDeadline(started + TimeUnit.SECONDS.toNanos(15)) {
                AppService.instance().getSignatureTimestamp(VideoInfoService.instance().client)
            }
            println("OneTube player warm-up completed in ${TimeUnit.NANOSECONDS.toMillis(System.nanoTime() - started)}ms")
        } catch (e: PublicPlaybackException) {
            println("OneTube player warm-up unavailable status=${e.status} elapsedMs=${TimeUnit.NANOSECONDS.toMillis(System.nanoTime() - started)}")
        } catch (_: Exception) {
            println("OneTube player warm-up unavailable elapsedMs=${TimeUnit.NANOSECONDS.toMillis(System.nanoTime() - started)}")
        }
    }

    fun more(owner: String, token: String): Page {
        val entry = pageTokens[token]?.takeIf { it.owner == owner && it.expires > System.currentTimeMillis() }
            ?: throw EngineException(404)
        val next = page(owner, listOfNotNull(manager.contentService.continueGroup(entry.group)))
        pageTokens.remove(token)
        return next
    }

    private fun page(owner: String, groups: List<MediaGroup>, grouped: Boolean = false): Page {
        val now = System.currentTimeMillis()
        pageTokens.entries.removeIf { it.value.expires <= now }
        if (grouped) {
            val rows = groups.take(20).mapNotNull { group ->
                val cards = group.mediaItems.orEmpty().mapNotNull(::toCard).distinctBy { it.videoId ?: it.playlistId ?: it.channelId }.take(40)
                cards.takeIf { it.isNotEmpty() }?.let { FeedRow(group.title.orEmpty(), it, continuation(owner, group, now)) }
            }
            return Page(rows.flatMap { it.items }.distinctBy { it.videoId ?: it.playlistId ?: it.channelId }.take(100), rows = rows)
        }
        val cards = groups.flatMap { it.mediaItems.orEmpty() }.mapNotNull(::toCard)
            .distinctBy { it.videoId ?: it.playlistId ?: it.channelId }.take(100)
        val next = groups.firstOrNull { !it.nextPageKey.isNullOrBlank() }?.let { continuation(owner, it, now) }
        return Page(cards, next)
    }

    private fun continuation(owner: String, group: MediaGroup, now: Long): String? {
        if (group.nextPageKey.isNullOrBlank()) return null
        while (pageTokens.size >= 128) pageTokens.remove(pageTokens.keys.first())
        return UUID.randomUUID().toString().also { pageTokens[it] = Continuation(owner, group, now + 300_000) }
    }

    private fun toCard(item: MediaItem): VideoCard? {
        val kind = when {
            !item.videoId.isNullOrBlank() && item.type != MediaItem.TYPE_PLAYLIST -> "VIDEO"
            item.type == MediaItem.TYPE_PLAYLIST && !item.playlistId.isNullOrBlank() -> "PLAYLIST"
            !item.channelId.isNullOrBlank() -> "CHANNEL"
            else -> return null
        }
        return VideoCard(kind, item.videoId, item.playlistId, item.channelId, item.title.orEmpty(),
            item.author, item.cardImageUrl, item.badgeText, item.isLive, item.isShorts, item.isUpcoming)
    }

    fun resolve(id: String, maxHeight: Int): Playback {
        val started = System.nanoTime()
        val deadline = started + TimeUnit.SECONDS.toNanos(22)
        val info = try {
            VideoInfoService.instance().getPublicFormatInfoOnce(id, deadline)
        } catch (e: PublicPlaybackException) {
            println("OneTube native resolution unavailable status=${e.status} elapsedMs=${TimeUnit.NANOSECONDS.toMillis(System.nanoTime() - started)}")
            throw when (e.status) {
                401, 403 -> EngineException(422, "upstream_denied")
                404, 410 -> EngineException(422, "upstream_unavailable")
                429 -> EngineException(429, "upstream_rate_limited")
                0 -> EngineException(503, if (System.nanoTime() >= deadline) "resolve_timeout" else "resolve_transport_failed")
                else -> EngineException(503, "resolve_failed")
            }
        } ?: throw EngineException(503, "resolve_empty")
        if (info.isUnplayable || info.videoId != id) throw EngineException(422, "video_unavailable")
        val headers = mapOf(
            "User-Agent" to (info.clientInfo?.userAgent ?: "Mozilla/5.0"),
            "Referer" to "https://www.youtube.com/",
        )
        val formats = info.adaptiveFormats.orEmpty().filter { isMediaUrl(it.url) && !it.isOtf && !it.isDrc }
        val videos = formats.filter { it.mimeType.orEmpty().startsWith("video/") }
        val audios = formats.filter { it.mimeType.orEmpty().startsWith("audio/") }
        val preferredVideos = videos.filter { it.height in 1..maxHeight }.sortedWith(
            compareByDescending<MediaFormat> { it.height }.thenByDescending { it.mimeType.orEmpty().contains("avc1") }
        ).distinctBy { it.height }.take(2)
        val preferredAudios = audios.sortedWith(
            compareByDescending<MediaFormat> { isOriginalAudio(it) }
                .thenByDescending { it.mimeType.orEmpty().contains("mp4a") }
                .thenByDescending { it.bitrate?.toLongOrNull() ?: 0 }
        ).take(2)
        val captions = info.subtitles.orEmpty().mapNotNull { subtitle ->
            subtitle.baseUrl?.takeIf(::isCaptionUrl)?.let { Caption(it, subtitle.languageCode ?: "und", subtitle.name) }
        }.take(40)
        fun playback(video: String, audio: String?, height: Int?): Playback {
            val expires = listOfNotNull(mediaExpiryMs(video), audio?.let(::mediaExpiryMs)).minOrNull()
            if (expires != null && expires <= System.currentTimeMillis() + 60_000L) throw EngineException(422, "media_expired")
            println("OneTube native resolution succeeded in ${TimeUnit.NANOSECONDS.toMillis(System.nanoTime() - started)}ms; split=${audio != null}; height=${height ?: 0}")
            return Playback(id, video, audio, headers, captions, height, listOfNotNull(height), expires)
        }
        fun vod(format: MediaFormat): String? {
            if (mediaExpiryMs(format.url)?.let { it <= System.currentTimeMillis() + 60_000L } == true) return null
            return mediaProbe.verifyVod(format.url, headers, deadline)
        }
        val hls = info.hlsManifestUrl?.takeIf(::isMediaUrl)
        if (info.isLive) {
            val manifest = hls?.let { mediaProbe.verifyManifest(it, headers, deadline) }
            return manifest?.let { playback(it, null, null) } ?: throw EngineException(422, "live_hls_unavailable")
        }
        // A high-enough combined track reduces decoder load and avoids split-track seek races.
        val combined = info.urlFormats.orEmpty().filter { isMediaUrl(it.url) && it.mimeType.orEmpty().startsWith("video/") && it.height in 1..maxHeight && !it.isOtf }
            .maxWithOrNull(compareBy<MediaFormat> { it.height }.thenBy { it.mimeType.orEmpty().contains("avc1") })
        if (combined != null && combined.height >= minOf(720, maxHeight)) {
            vod(combined)?.let { return playback(it, null, combined.height) }
        }
        for (video in preferredVideos) {
            val videoUrl = vod(video) ?: continue
            for (audio in preferredAudios) {
                val audioUrl = vod(audio) ?: continue
                return playback(videoUrl, audioUrl, video.height)
            }
            break
        }
        if (combined != null && combined.height < minOf(720, maxHeight)) {
            vod(combined)?.let { return playback(it, null, combined.height) }
        }
        hls?.let { mediaProbe.verifyManifest(it, headers, deadline) }?.let { return playback(it, null, null) }
        throw EngineException(422, "media_unverified")
    }

    fun segments(id: String): List<Segment> = manager.mediaItemService.getSponsorSegments(id).orEmpty()
        .filter { it.action == "skip" && it.startMs >= 0 && it.endMs > it.startMs }
        .map { Segment(it.startMs, it.endMs, it.category) }.take(100)
}

private fun strictHttpsHost(value: String?, allowed: (String) -> Boolean): Boolean = runCatching {
    val uri = java.net.URI(value ?: return false)
    uri.scheme == "https" && uri.userInfo == null && (uri.port == -1 || uri.port == 443) &&
        uri.host?.lowercase()?.let(allowed) == true
}.getOrDefault(false)

internal fun isMediaUrl(value: String?) = strictHttpsHost(value) { it == "googlevideo.com" || it.endsWith(".googlevideo.com") }
private fun isCaptionUrl(value: String?) = strictHttpsHost(value) { it == "www.youtube.com" || it == "youtube.com" }

internal fun mediaExpiryMs(value: String?): Long? {
    val url = value?.toHttpUrlOrNull() ?: return null
    val expiry = url.queryParameter("expire") ?: url.pathSegments.let { parts ->
        val index = parts.indexOf("expire")
        if (index >= 0) parts.getOrNull(index + 1) else null
    }
    return expiry?.toLongOrNull()?.takeIf { it > 0L && it <= Long.MAX_VALUE / 1_000L }?.times(1_000L)
}

private fun isOriginalAudio(format: MediaFormat): Boolean {
    val track = format.audioTrackId
    if (!track.isNullOrBlank()) return track.endsWith(".4")
    val language = format.language
    return language.isNullOrBlank() || language.contains("(original)", ignoreCase = true)
}
