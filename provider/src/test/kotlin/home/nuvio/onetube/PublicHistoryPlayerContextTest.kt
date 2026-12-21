package home.nuvio.onetube

import okhttp3.MediaType.Companion.toMediaType
import okhttp3.OkHttpClient
import okhttp3.Protocol
import okhttp3.Response
import okhttp3.ResponseBody.Companion.toResponseBody
import org.junit.jupiter.api.Test
import kotlin.test.assertEquals
import kotlin.test.assertFailsWith
import kotlin.test.assertNull

class PublicHistoryPlayerContextTest {
    private val script = "/s/player/abcdef123/tv-player-ias.vflset/tv-player-ias.js"

    @Test fun acceptsOnlyCurrentDeclaredPublicPlayerAndUnambiguousTimestamp() {
        assertEquals("https://www.youtube.com$script", historyPlayerScript("""{"player_url":"$script"}""")?.toString())
        assertNull(historyPlayerScript("""{"player_url":"https://evil.example$script"}"""))
        assertNull(historyPlayerScript("""{"player_url":"https://www.youtube.com:443$script"}"""))
        assertNull(historyPlayerScript("""{"player_url":"$script?token=abc"}"""))
        assertNull(historyPlayerScript("""{"player_url":"/s/player/abc/../other.js"}"""))
        assertNull(historyPlayerScript("""{"player_url":"$script","second":{"player_url":"/s/player/other/player.js"}}"""))
        assertEquals(20802, declaredHistoryTimestamp("function a(){return {signatureTimestamp:20802,other:1}};signatureTimestamp:20802"))
        assertNull(declaredHistoryTimestamp("signatureTimestamp:20802;signatureTimestamp:20803"))
        assertNull(declaredHistoryTimestamp("signatureTimestamp:20802001"))
        assertNull(declaredHistoryTimestamp("nothing"))
    }

    @Test fun fetchesOnlyPublicMetadataAndNeverUsesExpiredOrAmbiguousTimestamp() {
        var now = 1000L
        var calls = 0
        var source = "signatureTimestamp:20802"
        val client = OkHttpClient.Builder().addInterceptor { chain ->
            val request = chain.request()
            calls++
            assertEquals("www.youtube.com", request.url.host)
            assertNull(request.header("Authorization"))
            assertNull(request.header("Cookie"))
            assertNull(request.header("X-Goog-Pageid"))
            val value = if (request.url.encodedPath == "/tv") """{"player_url":"$script"}""" else source
            Response.Builder().request(request).protocol(Protocol.HTTP_1_1).code(200).message("fixture")
                .body(value.toResponseBody("text/plain".toMediaType())).build()
        }.build()
        val context = PublicHistoryPlayerContext(client) { now }
        assertEquals(20802, context.signatureTimestamp())
        assertEquals(20802, context.signatureTimestamp())
        assertEquals(2, calls)
        now += 15 * 60_000L
        source = "no timestamp"
        assertEquals("history_timestamp_unavailable", assertFailsWith<EngineException> { context.signatureTimestamp() }.reason)
        assertEquals(4, calls)
        assertFailsWith<EngineException> { context.signatureTimestamp() }
        assertEquals(4, calls)
        now += 30_000L
        source = "signatureTimestamp:20803"
        assertEquals(20803, context.signatureTimestamp())
        assertEquals(6, calls)
    }
}
