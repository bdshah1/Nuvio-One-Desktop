package home.nuvio.onetube

import com.google.gson.JsonParser
import com.liskovsoft.mediaserviceinterfaces.data.MediaGroup
import com.liskovsoft.youtubeapi.service.data.YouTubeMediaGroup
import com.liskovsoft.youtubeapi.service.data.YouTubeMediaItem
import kotlin.test.*

class FilteredSearchTest {
    @Test fun timeoutAndCompletionCommitAreMutuallyExclusive() {
        val late = SearchCompletion()
        assertNull(late.timeoutOrResult())
        var committed = false
        assertFailsWith<EngineException> { late.finish { committed = true; Page(emptyList()) } }
        assertFalse(committed)
        val done = SearchCompletion()
        val page = done.finish { Page(emptyList()) }
        assertEquals(page, done.timeoutOrResult())
        val racing = SearchCompletion()
        val entered = java.util.concurrent.CountDownLatch(1)
        val release = java.util.concurrent.CountDownLatch(1)
        val executor = java.util.concurrent.Executors.newFixedThreadPool(2)
        try {
            val completed = executor.submit<Page> { racing.finish { entered.countDown(); release.await(); Page(emptyList()) } }
            entered.await()
            val timeout = executor.submit<Page?> { racing.timeoutOrResult() }
            release.countDown()
            assertEquals(completed.get(), timeout.get())
        } finally { executor.shutdownNow() }
    }
    @Test fun cursorScopeExpirySingleUseAndOwnerFirstEviction() {
        val store = PageCursors<String>()
        val scope = SearchScope("a\\\"雪", SearchFilter.SHORTS, 1)
        val token = store.put("owner/1", "next", 0, scope)
        assertEquals("next", store.get(token, "owner/1", scope, 1))
        assertNull(store.get(token, "owner/2", scope, 1))
        assertNull(store.get(token, "owner/1", scope.copy(query = "other"), 1))
        assertNull(store.get(token, "owner/1", scope.copy(filter = SearchFilter.ALL), 1))
        assertNull(store.get(token, "owner/1", scope.copy(shelf = 0), 1))
        assertNull(store.get(token, "owner/1", null, 1))
        assertNull(store.get(token, "owner/1", scope, 300_000))
        assertEquals("next", store.get(token, "owner/1", scope, 2)) // failed use does not consume
        store.remove(token)
        assertNull(store.get(token, "owner/1", scope, 2))
        val other = store.put("other", "protected", 3)
        val first = store.put("owner/1", "first", 3)
        repeat(24) { store.put("owner/1", "$it", 3) }
        assertNull(store.get(first, "owner/1", null, 4))
        assertEquals("protected", store.get(other, "other", null, 4))
    }
    @Test fun filterIsClosedAndAbsentIsLegacy() {
        fun parse(value: String) = searchFilter(JsonParser.parseString(value).asJsonObject)
        assertNull(parse("{}"))
        for (filter in SearchFilter.entries) assertEquals(filter, parse("""{"filter":"${filter.name.lowercase()}"}"""))
        for (value in listOf("null", "true", "1", "\"ALL\"", "\"bogus\"")) {
            assertEquals(400, assertFailsWith<EngineException> { parse("""{"filter":$value}""") }.status)
        }
        assertEquals("guest:abc/2", verifiedGuestOwner("abc", 2, "search-more"))
    }

    @Test fun shelvesStayOrderedAndShortsOnlyMarksVideos() {
        val video = YouTubeMediaItem().apply { videoId = "11111111111"; title = "short" }
        val channel = YouTubeMediaItem().apply { channelId = "UC1234567890123456789012"; title = "channel" }
        fun group(name: String, key: String, item: YouTubeMediaItem) = YouTubeMediaGroup(MediaGroup.TYPE_SUGGESTIONS).apply {
            title = name; nextPageKey = key; mediaItems = listOf(item)
        }
        val page = projectBrowsePage(listOf(group("First", "a", video), group("Second", "b", channel)), true, "Results", true) { it.nextPageKey }
        assertEquals(listOf("First", "Second"), page.rows.map { it.title })
        assertEquals(listOf("a", "b"), page.rows.map { it.continuation })
        assertTrue(page.rows[0].items.single().isShorts)
        assertEquals("CHANNEL", page.rows[1].items.single().kind)
        assertFalse(page.rows[1].items.single().isShorts)
    }
}
