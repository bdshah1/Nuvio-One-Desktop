package home.nuvio.onetube

import com.google.gson.JsonParser
import org.junit.jupiter.api.Test
import kotlin.test.assertEquals
import kotlin.test.assertFailsWith
import kotlin.test.assertFalse
import kotlin.test.assertNotNull
import kotlin.test.assertNull
import kotlin.test.assertTrue

class HistoryProtocolTest {
    private val video = "11111111111"
    private val nonce = "A".repeat(16)
    private fun response(watchHost: String = "s.youtube.com", watchQuery: String = "ei=e&vm=v&of=o", id: String = video) =
        JsonParser.parseString("""{"playabilityStatus":{"status":"OK"},"videoDetails":{"videoId":"$id","lengthSeconds":"158400"},
            "playbackTracking":{"videostatsPlaybackUrl":{"baseUrl":"https://www.youtube.com/api/stats/playback?ei=e&vm=v&of=o"},
            "videostatsWatchtimeUrl":{"baseUrl":"https://$watchHost/api/stats/watchtime?$watchQuery"}}}""").asJsonObject

    @Test fun buildsOnlyFixedHostExactObservedRangeAndTreatsEmpty2xxAsTransportAck() {
        assertEquals("5.20260901", HistoryProtocol.DOWNGRADED_CLIENT_VERSION)
        val context = assertNotNull(HistoryProtocol.contextFromAuthenticatedPlayer(response(), video, nonce))
        val playback = HistoryProtocol.playback(context, 1000)
        val range = HistoryProtocol.watchtime(context, 1000, 7500)
        assertEquals("www.youtube.com", playback.host)
        assertEquals("/api/stats/playback", playback.encodedPath)
        assertEquals("1.000", playback.queryParameter("cmt"))
        assertEquals("www.youtube.com", range.host)
        assertEquals("/api/stats/watchtime", range.encodedPath)
        assertEquals("1.000", range.queryParameter("st"))
        assertEquals("7.500", range.queryParameter("et"))
        assertEquals("7.500", range.queryParameter("cmt"))
        assertEquals(nonce, range.queryParameter("cpn"))
        assertNull(range.queryParameter("final"))
        assertTrue(HistoryProtocol.acknowledged(204, 0))
        assertFalse(HistoryProtocol.acknowledged(302, 0))
        assertFailsWith<IllegalArgumentException> { HistoryProtocol.watchtime(context, 10_000, 5000) }
    }

    @Test fun rejectsMissingSessionBindingUnexpectedHostAndWrongVideo() {
        assertNull(HistoryProtocol.contextFromAuthenticatedPlayer(response(watchHost = "evil.example"), video, nonce))
        assertNull(HistoryProtocol.contextFromAuthenticatedPlayer(response(watchQuery = "ei=e&vm=v"), video, nonce))
        assertNull(HistoryProtocol.contextFromAuthenticatedPlayer(response(watchQuery = "ei=e&ei=other&vm=v&of=o"), video, nonce))
        assertNull(HistoryProtocol.contextFromAuthenticatedPlayer(response(id = "22222222222"), video, nonce))
        val malformed = response()
        malformed.obj("videoDetails")!!.add("isLiveContent", JsonParser.parseString("{}"))
        assertNull(HistoryProtocol.contextFromAuthenticatedPlayer(malformed, video, nonce))
    }
}
