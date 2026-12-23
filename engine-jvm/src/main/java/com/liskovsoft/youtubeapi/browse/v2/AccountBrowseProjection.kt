package com.liskovsoft.youtubeapi.browse.v2

import com.google.gson.Gson
import com.google.gson.JsonObject
import com.liskovsoft.mediaserviceinterfaces.data.MediaGroup
import com.liskovsoft.mediaserviceinterfaces.data.MediaItem
import com.liskovsoft.youtubeapi.browse.v2.gen.BrowseResultTV
import com.liskovsoft.youtubeapi.browse.v2.gen.GuideResult
import com.liskovsoft.youtubeapi.browse.v2.gen.getContinuationToken
import com.liskovsoft.youtubeapi.browse.v2.gen.getShelves
import com.liskovsoft.youtubeapi.browse.v2.gen.getTabs
import com.liskovsoft.youtubeapi.browse.v2.gen.getTVListRenderer
import com.liskovsoft.youtubeapi.browse.v2.gen.getItems
import com.liskovsoft.youtubeapi.browse.v2.gen.containsShorts
import com.liskovsoft.youtubeapi.browse.v2.gen.getBrowseId
import com.liskovsoft.youtubeapi.browse.v2.gen.getTitle
import com.liskovsoft.youtubeapi.browse.v2.gen.getThumbnails
import com.liskovsoft.youtubeapi.browse.v2.gen.getFirstSubs
import com.liskovsoft.youtubeapi.browse.v2.gen.getCollapsibleSubs
import com.liskovsoft.youtubeapi.common.models.gen.getOptimalResThumbnailUrl
import com.liskovsoft.youtubeapi.common.models.impl.mediagroup.BrowseMediaGroupTV
import com.liskovsoft.youtubeapi.common.models.impl.mediaitem.GuideMediaItem
import com.liskovsoft.youtubeapi.service.data.YouTubeMediaGroup
import com.liskovsoft.youtubeapi.service.data.YouTubeMediaItem
import com.liskovsoft.youtubeapi.common.models.impl.mediagroup.MediaGroupOptions
import com.liskovsoft.youtubeapi.common.models.impl.mediagroup.ShelfSectionMediaGroup
import com.liskovsoft.youtubeapi.common.models.impl.mediagroup.WatchNexContinuationMediaGroup
import com.liskovsoft.youtubeapi.next.v2.gen.WatchNextResultContinuation
import com.liskovsoft.youtubeapi.next.v2.gen.WatchNextResult
import com.liskovsoft.youtubeapi.next.v2.gen.getContinuationToken
import com.liskovsoft.youtubeapi.next.v2.gen.getShelves
import com.liskovsoft.youtubeapi.next.v2.impl.MediaItemMetadataImpl

/** Reuses One's TV renderers as a pure projection, with no service manager or HTTP calls. */
object AccountBrowseProjection {
    data class Result(val groups: List<MediaGroup>, val continuation: String?)

    data class SubscriptionSections(val relevant: List<MediaItem>, val latest: List<MediaItem>,
                                    val shorts: List<MediaItem>, val topChannels: List<MediaItem>,
                                    val channels: List<MediaItem>)

    private val gson = Gson()

    fun initial(body: JsonObject, groupType: Int): Result {
        val response = gson.fromJson(body, BrowseResultTV::class.java)
        require(response.contents?.tvBrowseRenderer?.content != null) { "Unrecognized TV browse response" }
        val options = MediaGroupOptions.forAccount(groupType)
        val shelves = response.getShelves().orEmpty().filterNotNull()
        val groups = if (shelves.isNotEmpty()) shelves.map { ShelfSectionMediaGroup(it, options) }
            else listOf(BrowseMediaGroupTV(response, options))
        return Result(groups, response.getContinuationToken())
    }

    fun subscriptions(body: JsonObject): SubscriptionSections {
        val response = gson.fromJson(body, BrowseResultTV::class.java)
        require(response.contents?.tvBrowseRenderer?.content != null) { "Unrecognized TV subscription response" }
        val tabs = response.getTabs().orEmpty()
        val all = tabs.firstOrNull { it.getBrowseId() == "FEsubscriptions" } ?: tabs.firstOrNull()
        val shelves = all?.getTVListRenderer()?.contents.orEmpty().filterNotNull()
        val hasRows = shelves.any { it.getItems()?.size == 3 }
        val options = MediaGroupOptions.forAccount(MediaGroup.TYPE_SUBSCRIPTIONS)
        fun items(shelf: com.liskovsoft.youtubeapi.browse.v2.gen.Shelf): List<MediaItem> =
            ShelfSectionMediaGroup(shelf, options).mediaItems.orEmpty().filterNotNull()
        val relevantShelf = if (hasRows) shelves.firstOrNull {
            !it.containsShorts() && !it.getItems().isNullOrEmpty() && it.getItems()?.size != 3
        } else null
        val shortsShelf = shelves.firstOrNull { it.containsShorts() && !it.getItems().isNullOrEmpty() }
        val latest = if (hasRows) shelves.filter { !it.containsShorts() && it.getItems()?.size == 3 }.flatMap(::items)
                     else initial(body, MediaGroup.TYPE_SUBSCRIPTIONS).groups.flatMap { it.mediaItems.orEmpty().filterNotNull() }
        val channelItems = tabs.mapNotNull { tab ->
            val id = tab.getBrowseId()?.takeIf { it.matches(Regex("UC[A-Za-z0-9_-]{22}")) } ?: return@mapNotNull null
            val title = tab.getTitle()?.takeIf { it.isNotBlank() } ?: return@mapNotNull null
            YouTubeMediaItem.fromIds(null, id).apply { this.title = title; cardImageUrl = tab.getThumbnails()?.getOptimalResThumbnailUrl() }
        }
        val distinct = channelItems.distinctBy { it.channelId }
        val split = channelItems.size - distinct.size
        val suffix = channelItems.drop(split)
        val validSplit = suffix.map { it.channelId }.distinct().size == distinct.size
        return SubscriptionSections(relevantShelf?.let(::items).orEmpty(), latest,
            shortsShelf?.let(::items).orEmpty(), if (validSplit) channelItems.take(split) else emptyList(), distinct)
    }

    fun continuation(body: JsonObject, groupType: Int): Result {
        val response = gson.fromJson(body, WatchNextResultContinuation::class.java)
        require(response.continuationContents != null || response.contents != null) { "Unrecognized TV continuation" }
        val options = MediaGroupOptions.forAccount(groupType)
        val shelves = response.getShelves().orEmpty().filterNotNull()
        val groups = if (shelves.isNotEmpty()) shelves.map { ShelfSectionMediaGroup(it, options) }
            else listOf(WatchNexContinuationMediaGroup(response, options))
        return Result(groups, response.getContinuationToken())
    }

    fun related(body: JsonObject): Result {
        val response = gson.fromJson(body, WatchNextResult::class.java)
        require(response.contents?.singleColumnWatchNextResults != null) { "Unrecognized TV watch-next response" }
        // The renderer is pure. Do not use WatchNextServiceWrapper, which can
        // access the desktop engine's globally cached playlist state.
        val groups = MediaItemMetadataImpl(response).suggestions.orEmpty().filterNotNull()
        return Result(groups, null)
    }

    fun channels(body: JsonObject): Result {
        val response = gson.fromJson(body, BrowseResultTV::class.java)
        require(response.contents?.tvBrowseRenderer?.content != null) { "Unrecognized TV subscription response" }
        val tabs = response.getTabs().orEmpty()
        val channels = tabs.mapNotNull { tab ->
            val channel = tab.getBrowseId()?.takeIf { it.matches(Regex("UC[A-Za-z0-9_-]{22}")) } ?: return@mapNotNull null
            val title = tab.getTitle()?.takeIf { it.isNotBlank() } ?: return@mapNotNull null
            // TabMediaItem intentionally omits channelId in the desktop navigation
            // model. Account Web needs the actual browsable channel identity.
            YouTubeMediaItem.fromIds(null, channel).apply {
                this.title = title
                cardImageUrl = tab.getThumbnails()?.getOptimalResThumbnailUrl()
            }
        }
        return channelResult(channels)
    }

    fun guide(body: JsonObject): Result {
        val response = gson.fromJson(body, GuideResult::class.java)
        require(response.items != null) { "Unrecognized TV guide response" }
        val channels = (response.getFirstSubs().orEmpty() + response.getCollapsibleSubs().orEmpty()).mapNotNull {
            it?.let(::GuideMediaItem)
        }
        return channelResult(channels)
    }

    private fun channelResult(channels: List<MediaItem>): Result = Result(listOf(
        YouTubeMediaGroup(MediaGroup.TYPE_CHANNEL_UPLOADS).apply { mediaItems = channels }
    ), null)
}
