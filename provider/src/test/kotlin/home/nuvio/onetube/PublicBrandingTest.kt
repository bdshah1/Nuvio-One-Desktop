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
    @Test fun provenanceExpiresAndBatchIsBounded() {
        var now = 0L
        val service = PublicBranding({now}) { _, _ -> "title" }
        service.remember("g", Page(listOf(card("11111111111"))))
        assertEquals(400, assertFailsWith<EngineException> { service.lookup("g", List(7) { "11111111111" }) }.status)
        now = 300_000
        assertEquals(403, assertFailsWith<EngineException> { service.lookup("g", listOf("11111111111")) }.status)
    }
}
