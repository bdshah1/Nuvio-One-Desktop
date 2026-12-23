package home.nuvio.onetube

import org.junit.jupiter.api.Test
import kotlin.test.*

class PublicBrandingTest {
    private fun card(id:String) = VideoCard("VIDEO", id, null, null, "Original", null, null, null, false, false)
    @Test fun onlySeenPublicIdsCanLeaveAndCacheAvoidsRepeat() {
        var calls = 0
        val service = PublicBranding({1000L}) { id, _ -> calls++; if (id == "11111111111") " New title " else null }
        service.remember("guest-a/1", Page(listOf(card("11111111111"),card("22222222222"))))
        assertEquals(mapOf("11111111111" to "New title"), service.lookup("guest-a/1", listOf("11111111111", "22222222222", "11111111111")))
        assertEquals(2, calls)
        service.lookup("guest-a/1", listOf("11111111111", "22222222222"))
        assertEquals(2, calls)
        assertEquals(403, assertFailsWith<EngineException> { service.lookup("guest-a/1", listOf("11111111111", "33333333333")) }.status)
        assertEquals(403, assertFailsWith<EngineException> { service.lookup("guest-b/1", listOf("11111111111")) }.status)
        assertEquals(2, calls)
    }
    @Test fun onlyFirstTrustedNonOriginalTitleIsUsed() {
        val second = """{"original":false,"votes":4,"title":"Other"}"""
        assertNull(parseBrandingTitle("""{"titles":[{"original":true,"votes":9,"title":"Original"},$second]}"""))
        assertNull(parseBrandingTitle("""{"titles":[{"original":false,"votes":-1,"title":"Untrusted"},$second]}"""))
        assertNull(parseBrandingTitle("""{"titles":[{"votes":1,"title":"Missing original flag"}]}"""))
        assertNull(parseBrandingTitle("""{"titles":[{"original":false,"votes":"3","title":"String votes"}]}"""))
        assertEquals("A Word > punctuation", parseBrandingTitle("""{"titles":[{"original":false,"votes":0,"title":"A >Word > punctuation"}]}"""))
        assertEquals("Locked", parseBrandingTitle("""{"titles":[{"original":false,"locked":true,"votes":-2,"title":"Locked"}]}"""))
        assertNull(parseBrandingTitle("""{"titles":[]}"""))
    }
    @Test fun provenanceExpiresAndBatchIsBounded() {
        var now = 0L
        val service = PublicBranding({now}) { _, _ -> "title" }
        service.remember("g", Page(listOf(card("11111111111"))))
        assertEquals(400, assertFailsWith<EngineException> { service.lookup("g", List(7) { "11111111111" }) }.status)
        now = 300_000
        assertEquals(403, assertFailsWith<EngineException> { service.lookup("g", listOf("11111111111")) }.status)
    }
}
