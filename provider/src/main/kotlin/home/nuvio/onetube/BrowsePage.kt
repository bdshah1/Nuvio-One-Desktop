package home.nuvio.onetube

import com.liskovsoft.mediaserviceinterfaces.data.MediaGroup
import com.liskovsoft.mediaserviceinterfaces.data.MediaItem

/** Preserve the provider's established flat DTO and optional ordered shelf projection. */
internal fun projectBrowsePage(
    groups: List<MediaGroup>, grouped: Boolean, unnamedTitle: String?,
    forceShorts: Boolean = false,
    continuation: (MediaGroup) -> String?,
): Page {
    if (grouped) {
        val rows = groups.take(20).mapNotNull { group ->
            val cards = group.mediaItems.orEmpty().mapNotNull { toCard(it, forceShorts) }.distinctBy(::cardKey).take(40)
            val title = group.title.orEmpty().let { if (it.isBlank() && unnamedTitle != null) unnamedTitle else it }
            cards.takeIf { it.isNotEmpty() }?.let { FeedRow(title, it, continuation(group)) }
        }
        return Page(rows.flatMap { it.items }.distinctBy(::cardKey).take(100), rows = rows)
    }
    val cards = groups.flatMap { it.mediaItems.orEmpty() }.mapNotNull { toCard(it, forceShorts) }.distinctBy(::cardKey).take(100)
    val next = groups.firstOrNull { !it.nextPageKey.isNullOrBlank() }?.let(continuation)
    return Page(cards, next)
}

private fun cardKey(card: VideoCard) = card.kind to when (card.kind) {
    "VIDEO" -> card.videoId
    "PLAYLIST" -> card.playlistId
    else -> card.channelId
}

private fun toCard(item: MediaItem, forceShorts: Boolean = false): VideoCard? {
    val kind = when {
        !item.videoId.isNullOrBlank() && item.type != MediaItem.TYPE_PLAYLIST -> "VIDEO"
        item.type == MediaItem.TYPE_PLAYLIST && !item.playlistId.isNullOrBlank() -> "PLAYLIST"
        !item.channelId.isNullOrBlank() -> "CHANNEL"
        else -> return null
    }
    return VideoCard(kind, item.videoId, item.playlistId, item.channelId, item.title.orEmpty(),
        item.author, item.cardImageUrl, item.badgeText, item.isLive, item.isShorts || (forceShorts && kind == "VIDEO"), item.isUpcoming)
}
