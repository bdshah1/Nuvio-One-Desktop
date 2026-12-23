package com.liskovsoft.youtubeapi.search.v2.gen

import com.google.gson.Gson
import kotlin.test.Test
import kotlin.test.assertEquals

class SearchRendererTest {
    @Test fun mixedGridAndShelfContinuationsRemainIndependent() {
        val json = """{"contents":{"sectionListRenderer":{"contents":[
          {"gridRenderer":{"items":[{"videoRenderer":{"videoId":"11111111111"}}],"continuations":[{"nextContinuationData":{"continuation":"grid-next"}}]}},
          {"shelfRenderer":{"content":{"gridRenderer":{"items":[{"videoRenderer":{"videoId":"22222222222"}}],"continuations":[{"nextContinuationData":{"continuation":"shelf-next"}}]}}}}
        ]}}}"""
        val sections = Gson().fromJson(json, SearchResult::class.java).getSections()!!
        assertEquals(listOf("grid-next", "shelf-next"), sections.map { it?.nextPageKey })
        assertEquals(listOf(1, 1), sections.map { it?.itemWrappers?.size })
    }
}
