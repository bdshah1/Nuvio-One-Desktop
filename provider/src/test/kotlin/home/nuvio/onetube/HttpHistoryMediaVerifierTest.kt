package home.nuvio.onetube

import okhttp3.MediaType.Companion.toMediaType
import okhttp3.OkHttpClient
import okhttp3.Protocol
import okhttp3.Response
import okhttp3.ResponseBody.Companion.toResponseBody
import okio.Buffer
import org.junit.jupiter.api.Test
import java.util.UUID
import kotlin.test.assertEquals
import kotlin.test.assertNotNull
import kotlin.test.assertNull

class HttpHistoryMediaVerifierTest {
    @Test fun fixedInternalProofRouteVerifiesExactOwnerSlotUuidVideoAndSession() {
        val owner = AccountOwnerKey(UUID.randomUUID(), 1, UUID.randomUUID())
        val video = "11111111111"
        val media = "a".repeat(32)
        val key = "fixture-secret-" + "a".repeat(32)
        var status = 200
        var returnedVideo = video
        var calls = 0
        val http = OkHttpClient.Builder().addInterceptor { chain ->
            calls++
            val request = chain.request()
            assertEquals(HttpHistoryMediaVerifier.PROOF_URL, request.url.toString())
            assertEquals(key, request.header("X-OneTube-Internal-Key"))
            assertNull(request.header("Authorization"))
            val buffer = Buffer()
            request.body!!.writeTo(buffer)
            val payload = com.google.gson.JsonParser.parseString(buffer.readUtf8()).asJsonObject
            assertEquals(owner.user.toString(), payload.text("userId"))
            assertEquals(owner.profile.toString(), payload.text("profileUuid"))
            assertEquals(1L, payload.number("profile"))
            assertEquals(video, payload.text("videoId"))
            assertEquals(media, payload.text("mediaSessionId"))
            val body = jsonObject("userId" to owner.user.toString(), "profile" to owner.slot, "profileUuid" to owner.profile.toString(),
                "mediaSessionId" to media, "videoId" to returnedVideo, "durationMs" to 158_400_000L,
                "expiresAt" to 10_000L, "lastMediaDeliveryAt" to 9_000L, "active" to true, "live" to false)
            Response.Builder().request(request).protocol(Protocol.HTTP_1_1).code(status).message("fixture")
                .body(body.toString().toResponseBody("application/json".toMediaType())).build()
        }.build()
        val verifier = HttpHistoryMediaVerifier(key, http)
        assertEquals(158_400_000L, assertNotNull(verifier.verify(owner, media, video)).durationMs)
        returnedVideo = "22222222222"
        assertNull(verifier.verify(owner, media, video))
        returnedVideo = video
        status = 302
        assertNull(verifier.verify(owner, media, video))
        assertEquals(3, calls)
        assertNull(verifier.verify(owner, "../secret", video))
        assertEquals(3, calls)
    }
}
