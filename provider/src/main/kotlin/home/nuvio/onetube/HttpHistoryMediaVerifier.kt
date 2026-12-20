package home.nuvio.onetube

import com.google.gson.JsonParser
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.RequestBody.Companion.toRequestBody
import java.net.Proxy
import java.nio.file.Files
import java.nio.file.Path
import java.time.Duration

/** Fixed internal media service route, reachable over the private encrypted overlay only. */
internal class HttpHistoryMediaVerifier(private val serviceKey: String, client: OkHttpClient = OkHttpClient()) : HistoryMediaVerifier {
    companion object {
        const val PROOF_URL = "http://media:8101/internal/onetube/history-proof"
        fun fromKeyFile(path: Path): HttpHistoryMediaVerifier {
            val bytes = Files.newInputStream(path).use { it.readNBytes(129) }
            return try { HttpHistoryMediaVerifier(bytes.decodeToString()) } finally { bytes.fill(0) }
        }
    }

    init { require(serviceKey.length in 32..128 && printableToken(serviceKey, 128)) }

    private val http = client.newBuilder().proxy(Proxy.NO_PROXY).followRedirects(false).followSslRedirects(false)
        .retryOnConnectionFailure(false).callTimeout(Duration.ofSeconds(3)).build()

    override fun verify(owner: AccountOwnerKey, mediaSessionId: String, videoId: String): HistoryMediaProof? = runCatching {
        if (!mediaSessionId.matches(Regex("[a-f0-9]{32}")) || !videoId.matches(Regex("[A-Za-z0-9_-]{11}"))) return null
        val body = jsonObject("userId" to owner.user.toString(), "profile" to owner.slot, "profileUuid" to owner.profile.toString(),
            "mediaSessionId" to mediaSessionId, "videoId" to videoId)
        val request = Request.Builder().url(PROOF_URL).header("X-OneTube-Internal-Key", serviceKey)
            .post(body.toString().toRequestBody("application/json".toMediaType())).build()
        http.newCall(request).execute().use { response ->
            if (response.code != 200) return null
            val bytes = response.body?.byteStream()?.readNBytes(4097) ?: return null
            if (bytes.size > 4096) return null
            val proof = JsonParser.parseString(bytes.decodeToString()).asJsonObject
            val verifiedOwner = AccountOwnerKey(parseUuid(proof.text("userId")) ?: return null,
                proof.number("profile")?.takeIf { it in 1..6 }?.toInt() ?: return null,
                parseUuid(proof.text("profileUuid")) ?: return null)
            if (verifiedOwner != owner || proof.text("mediaSessionId") != mediaSessionId || proof.text("videoId") != videoId)
                return null
            fun boolean(name: String) = proof.get(name)?.takeIf { it.isJsonPrimitive && it.asJsonPrimitive.isBoolean }?.asBoolean
            HistoryMediaProof(verifiedOwner, mediaSessionId, videoId, proof.number("durationMs") ?: return null,
                proof.number("expiresAt") ?: return null, proof.number("lastMediaDeliveryAt") ?: return null,
                boolean("active") ?: return null, boolean("live") ?: return null)
        }
    }.getOrNull()
}
