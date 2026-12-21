package home.nuvio.onetube

import com.liskovsoft.googlecommon.common.helpers.DefaultHeaders
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.OkHttpClient
import okhttp3.Protocol
import okhttp3.Request
import okhttp3.Response
import okhttp3.ResponseBody.Companion.toResponseBody
import okio.Buffer
import org.junit.jupiter.api.Test
import kotlin.test.assertEquals
import kotlin.test.assertFailsWith
import kotlin.test.assertFalse
import kotlin.test.assertNotNull
import kotlin.test.assertNull
import kotlin.test.assertTrue

/** Interceptor fixtures only. No DNS, HTTP or actual Google mutation is performed. */
class GoogleHistoryTransportTest {
    private val tokens = AccountTokens("fixture-access", "fixture-refresh", Long.MAX_VALUE, "123456789012345678901",
        DeviceConfig("fixture.apps.googleusercontent.com", "fixture-client-secret"))
    private val primary = AccountIdentity("yt-primary:subject_123456789012345678901", "Primary", null, null)
    private val brand = AccountIdentity("yt-page:987654321", "Brand", null, "987654321")
    private val video = "11111111111"
    private val nonce = "B".repeat(16)
    private val calls = mutableListOf<Request>()
    private var statsCode = 204
    private var metadataCode = 200
    private var metadata = """{"playabilityStatus":{"status":"OK"},"videoDetails":{"videoId":"$video","lengthSeconds":"158400"},
        "responseContext":{"visitorData":"selected-visitor"},"playbackTracking":{
        "videostatsWatchtimeUrl":{"baseUrl":"https://s.youtube.com/api/stats/watchtime?ei=e&vm=v&of=o"}}}"""
    private val http = OkHttpClient.Builder().addInterceptor { chain ->
        val request = chain.request()
        calls += request
        val player = request.url.encodedPath == "/youtubei/v1/player"
        Response.Builder().request(request).protocol(Protocol.HTTP_1_1).code(if (player) metadataCode else statsCode)
            .message("fixture").body((if (player) metadata else "").toResponseBody("application/json".toMediaType())).build()
    }.build()
    private val transport = GoogleTVAccountTransport({ error("Existing grant must never re-fetch client configuration") },
        historyEnabled = true, historyClient = http, historyTimestamp = { 20802 })

    @Test fun authenticatedDowngradedMetadataAndExactBrandScopedStatusOnlyStats() {
        val context = assertNotNull(transport.prepareHistory(tokens, brand, video, nonce, "initial-visitor"))
        val player = calls.single()
        assertEquals("https", player.url.scheme)
        assertEquals("www.youtube.com", player.url.host)
        assertEquals("/youtubei/v1/player", player.url.encodedPath)
        assertEquals("5.20260901", player.header("X-YouTube-Client-Version"))
        assertEquals(HistoryProtocol.DOWNGRADED_USER_AGENT, player.header("User-Agent"))
        assertEquals("Bearer fixture-access", player.header("Authorization"))
        assertEquals("987654321", player.header("X-Goog-Pageid"))
        assertEquals("initial-visitor", player.header("X-Goog-Visitor-Id"))
        val bodyBuffer = Buffer()
        player.body!!.writeTo(bodyBuffer)
        val body = com.google.gson.JsonParser.parseString(bodyBuffer.readUtf8()).asJsonObject
        assertEquals(nonce, body.text("cpn"))
        assertEquals(video, body.text("videoId"))
        assertEquals(20802L, body.obj("playbackContext")?.obj("contentPlaybackContext")?.number("signatureTimestamp"))
        assertNull(player.url.queryParameter("key"))
        assertNull(player.header("Cookie"))
        assertEquals(brand.id, context.identityId)
        transport.beginHistory(tokens, brand, context, 1000)
        transport.reportHistory(tokens, brand, context, 1000, 6000)
        assertEquals(listOf("/youtubei/v1/player", "/api/stats/playback", "/api/stats/watchtime"), calls.map { it.url.encodedPath })
        for (request in calls.drop(1)) {
            assertEquals("www.youtube.com", request.url.host)
            assertEquals(DefaultHeaders.APP_USER_AGENT, request.header("User-Agent"))
            assertEquals("Bearer fixture-access", request.header("Authorization"))
            assertEquals("987654321", request.header("X-Goog-Pageid"))
            assertEquals("selected-visitor", request.header("X-Goog-Visitor-Id"))
            assertEquals(nonce, request.url.queryParameter("cpn"))
            assertNull(request.url.queryParameter("final"))
        }
        assertEquals("1.000", calls.last().url.queryParameter("st"))
        assertEquals("6.000", calls.last().url.queryParameter("et"))
        assertEquals(403, assertFailsWith<EngineException> { transport.reportHistory(tokens, primary, context, 6000, 7000) }.status)
        assertEquals(3, calls.size)
    }

    @Test fun missingMetadataDeniedAndAmbiguousWritesNeverFallBackOrRetry() {
        val context = assertNotNull(transport.prepareHistory(tokens, primary, video, nonce, null))
        assertNull(calls.single().header("X-Goog-Pageid"))
        statsCode = 403
        assertEquals("history_google_denied", assertFailsWith<EngineException> { transport.beginHistory(tokens, primary, context, 0) }.reason)
        assertEquals(2, calls.size)
        statsCode = 401
        assertEquals("youtube_reauthorize", assertFailsWith<EngineException> { transport.beginHistory(tokens, primary, context, 0) }.reason)
        assertEquals(3, calls.size)
        statsCode = 503
        assertEquals("history_update_unverified", assertFailsWith<EngineException> { transport.reportHistory(tokens, primary, context, 0, 1000) }.reason)
        assertEquals(4, calls.size)
        metadata = """{"playabilityStatus":{"status":"OK"},"videoDetails":{"videoId":"$video","lengthSeconds":"158400"}}"""
        assertNull(transport.prepareHistory(tokens, primary, video, nonce, null))
        assertEquals(5, calls.size)
        metadataCode = 401
        assertEquals("youtube_reauthorize", assertFailsWith<EngineException> { transport.prepareHistory(tokens, primary, video, nonce, null) }.reason)
        assertEquals(6, calls.size)
        val disabled = GoogleTVAccountTransport({ error("unused") }, historyClient = http)
        assertFalse(disabled.historyTrackingAvailable)
        assertEquals(403, assertFailsWith<EngineException> { disabled.prepareHistory(tokens, primary, video, nonce, null) }.status)
        assertEquals(6, calls.size)
        assertTrue(transport.historyTrackingAvailable)
    }

    @Test fun genericPlayerDenialIsVideoScopedButExplicitAccountOrPauseDenialIsHonored() {
        val validMetadata = metadata
        metadataCode = 403
        metadata = """{"error":{"status":"PERMISSION_DENIED"}}"""
        assertNull(transport.prepareHistory(tokens, primary, video, nonce, null))
        assertEquals(1, calls.size)
        metadata = """{"error":{"status":"WATCH_HISTORY_PAUSED"}}"""
        assertEquals("history_paused", assertFailsWith<EngineException> {
            transport.prepareHistory(tokens, primary, video, nonce, null)
        }.reason)
        metadata = """{"error":{"reason":"ACCOUNT_DISABLED"}}"""
        assertEquals("history_google_denied", assertFailsWith<EngineException> {
            transport.prepareHistory(tokens, primary, video, nonce, null)
        }.reason)
        metadataCode = 200
        metadata = validMetadata
        assertNotNull(transport.prepareHistory(tokens, primary, video, nonce, null))
        assertEquals(4, calls.size)
    }
}
