package com.liskovsoft.youtubeapi.search.v2.gen

import com.liskovsoft.youtubeapi.common.models.gen.ItemWrapper
import com.liskovsoft.youtubeapi.browse.v2.gen.getContinuationToken
import com.liskovsoft.youtubeapi.next.v2.gen.getContinuationToken
import com.liskovsoft.youtubeapi.next.v2.gen.getItemWrappers
import com.liskovsoft.youtubeapi.next.v2.gen.getTitle

internal fun SearchResult.getNextPageKey() = getSections()?.firstOrNull()?.nextPageKey
internal fun SearchResult.getItemWrappers(): List<ItemWrapper?>? = getSections()?.firstOrNull()?.itemWrappers
internal fun SearchResult.getSections(): List<SearchSection?>? = getContents()?.mapNotNull {
    SearchSection(
        it?.shelfRenderer?.getTitle(),
        it?.shelfRenderer?.getContinuationToken() ?: it?.shelfRenderer?.content?.gridRenderer?.getContinuationToken() ?: it?.gridRenderer?.getContinuationToken(),
        it?.shelfRenderer?.getItemWrappers() ?: it?.gridRenderer?.items
    )
}
private fun SearchResult.getContents() = contents?.sectionListRenderer?.contents
