package home.nuvio.onetube

import com.google.gson.JsonParser
import com.liskovsoft.mediaserviceinterfaces.data.MediaGroup
import com.liskovsoft.youtubeapi.service.data.YouTubeMediaGroup
import com.liskovsoft.youtubeapi.service.data.YouTubeMediaItem
import kotlin.test.Test
import kotlin.test.assertEquals
import kotlin.test.assertFailsWith
import kotlin.test.assertFalse
import kotlin.test.assertNull
import kotlin.test.assertTrue

class RelatedBrowsePageTest {
    @Test fun groupedProjectionPreservesShelfOrderTitlesDuplicatesAndContinuations() {
        val recommended = shelf("Recommended", "recommended-next", "11111111111", "22222222222")
        val suggestions = shelf(" ", "suggested-next", "22222222222", "33333333333")
        val other = shelf("From this channel", null, "44444444444")
        val groups = listOf(recommended, suggestions, other)
        val page = projectBrowsePage(groups, true, "Suggestions") { it.nextPageKey?.let { key -> "opaque-$key" } }
        assertEquals(listOf("Recommended", "Suggestions", "From this channel"), page.rows.map { it.title })
        assertEquals(listOf("11111111111", "22222222222"), page.rows[0].items.map { it.videoId })
        assertEquals(listOf("22222222222", "33333333333"), page.rows[1].items.map { it.videoId })
        assertEquals(listOf("opaque-recommended-next", "opaque-suggested-next", null), page.rows.map { it.continuation })
        assertEquals(listOf("11111111111", "22222222222", "33333333333", "44444444444"), page.items.map { it.videoId })
        assertNull(page.continuation)
    }

    @Test fun legacyFlatContractAndGroupedOptInAreIndependent() {
        val groups = listOf(shelf("Recommended", "first-next", "11111111111"),
            shelf("Suggestions", "second-next", "11111111111", "22222222222"))
        val flat = projectBrowsePage(groups, false, "Suggestions") { it.nextPageKey?.let { key -> "opaque-$key" } }
        assertEquals(listOf("11111111111", "22222222222"), flat.items.map { it.videoId })
        assertEquals("opaque-first-next", flat.continuation)
        assertTrue(flat.rows.isEmpty())
        assertFalse(relatedGrouped(JsonParser.parseString("{}").asJsonObject))
        assertFalse(relatedGrouped(JsonParser.parseString("""{"grouped":false}""").asJsonObject))
        assertTrue(relatedGrouped(JsonParser.parseString("""{"grouped":true}""").asJsonObject))
        assertEquals(400, assertFailsWith<EngineException> {
            relatedGrouped(JsonParser.parseString("""{"grouped":"true"}""").asJsonObject)
        }.status)
    }

    private fun shelf(name: String, cursor: String?, vararg ids: String) = YouTubeMediaGroup(MediaGroup.TYPE_SUGGESTIONS).apply {
        title = name
        nextPageKey = cursor
        mediaItems = ids.map { id -> YouTubeMediaItem().apply { videoId = id; title = "Video $id" } }
    }
}
