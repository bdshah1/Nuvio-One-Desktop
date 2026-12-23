package home.nuvio.onetube

import com.google.gson.JsonParser
import okhttp3.HttpUrl.Companion.toHttpUrl
import okhttp3.OkHttpClient
import okhttp3.Request
import java.util.concurrent.Semaphore
import java.util.concurrent.TimeUnit

/** Opt-in branding only for IDs actually returned by this guest's public feed/search. */
internal class PublicBranding(private val now: () -> Long = System::currentTimeMillis,
                              private val fetch: (String, Long) -> String? = ::fetchBranding) {
    private data class Seen(val ids: LinkedHashSet<String>, var expires: Long)
    private data class Entry(val title: String?, val expires: Long)
    private val seen = linkedMapOf<String, Seen>()
    private val cache = linkedMapOf<String, Entry>()
    private val slots = Semaphore(2)
    @Synchronized fun remember(owner: String, page: Page) {
        seen.entries.removeIf { it.value.expires <= now() }
        while (seen.size >= 128 && owner !in seen) seen.remove(seen.keys.first())
        val state = seen.getOrPut(owner) { Seen(linkedSetOf(), now()+300_000L) }
        state.expires = now()+300_000L
        for (card in page.items + page.rows.flatMap { it.items }) {
            val id = card.videoId?.takeIf { card.kind == "VIDEO" && it.matches(Regex("[A-Za-z0-9_-]{11}")) } ?: continue
            state.ids.remove(id); state.ids.add(id)
            while (state.ids.size > 500) state.ids.remove(state.ids.first())
        }
    }
    fun lookup(owner: String, ids: List<String>): Map<String,String> {
        if (ids.isEmpty() || ids.size > 6 || ids.any { !it.matches(Regex("[A-Za-z0-9_-]{11}")) }) throw EngineException(400, "invalid_request")
        val unique = ids.distinct()
        synchronized(this) {
            val state = seen[owner]?.takeIf { it.expires > now() } ?: throw EngineException(403, "public_video_unverified")
            if (unique.any { it !in state.ids }) throw EngineException(403, "public_video_unverified")
        }
        val result = linkedMapOf<String,String>()
        val deadline = System.nanoTime() + TimeUnit.SECONDS.toNanos(3)
        for (id in unique) {
            val hit = synchronized(this) { cache[id]?.takeIf { it.expires > now() } }
            if (hit != null) { hit.title?.let { result[id] = it }; continue }
            val remaining = deadline - System.nanoTime()
            if (remaining <= 0 || !slots.tryAcquire()) break
            val value = try { fetch(id, remaining)?.trim()?.take(250)?.takeIf { it.isNotEmpty() } } catch (_: Exception) { null } finally { slots.release() }
            synchronized(this) {
                while (cache.size >= 1000 && id !in cache) cache.remove(cache.keys.first())
                cache[id] = Entry(value, now()+300_000L)
            }
            value?.let { result[id] = it }
        }
        return result
    }
}

private val brandingHttp = OkHttpClient.Builder().followRedirects(false).followSslRedirects(false).callTimeout(3, TimeUnit.SECONDS).build()
private fun fetchBranding(id: String, remainingNanos: Long): String? {
    val url = "https://sponsor.ajay.app/api/branding".toHttpUrl().newBuilder().addQueryParameter("videoID", id).build()
    val call = brandingHttp.newCall(Request.Builder().url(url).get().build())
    call.timeout().timeout(remainingNanos, TimeUnit.NANOSECONDS)
    return call.execute().use { response ->
        if (!response.isSuccessful) return@use null
        val bytes = response.body?.byteStream()?.readNBytes(65_537) ?: return@use null
        if (bytes.size > 65_536) return@use null
        parseBrandingTitle(bytes.decodeToString())
    }
}

/** Only the highest-ranked, trusted non-original title can replace the original. */
internal fun parseBrandingTitle(body: String): String? {
    return try {
        val titles = JsonParser.parseString(body).asJsonObject.getAsJsonArray("titles") ?: return null
        val row = titles.firstOrNull()?.takeIf { it.isJsonObject }?.asJsonObject ?: return null
        val original = row.get("original")?.takeIf { it.isJsonPrimitive && it.asJsonPrimitive.isBoolean }?.asBoolean ?: return null
        if (original) return null
        val locked = row.get("locked")?.takeIf { it.isJsonPrimitive && it.asJsonPrimitive.isBoolean }?.asBoolean == true
        val votes = row.get("votes")?.takeIf { it.isJsonPrimitive && it.asJsonPrimitive.isNumber }?.asDouble
        if (!locked && (votes == null || !votes.isFinite() || votes < 0)) return null
        row.get("title")?.takeIf { it.isJsonPrimitive && it.asJsonPrimitive.isString }?.asString
            ?.replace(Regex(">(?=[\\p{L}\\p{N}_])"), "")?.trim()?.take(250)?.takeIf { it.isNotEmpty() }
    } catch (_: Exception) { null }
}
