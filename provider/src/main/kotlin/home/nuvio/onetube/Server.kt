package home.nuvio.onetube

import com.google.gson.Gson
import com.google.gson.JsonObject
import com.google.gson.JsonParser
import com.sun.net.httpserver.HttpExchange
import com.sun.net.httpserver.HttpServer
import okhttp3.HttpUrl.Companion.toHttpUrlOrNull
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.RequestBody.Companion.toRequestBody
import java.net.InetSocketAddress
import java.nio.file.Path
import java.time.Duration
import java.util.concurrent.Executors
import java.util.concurrent.CompletableFuture
import java.util.concurrent.ExecutionException
import java.util.concurrent.Semaphore
import java.util.concurrent.TimeUnit
import java.util.concurrent.TimeoutException

internal fun configuredHomeAccountBase(): String? =
    System.getenv("NUVIO_HOME_ACCOUNT_URL")?.trim()?.toHttpUrlOrNull()?.takeIf { url ->
        url.isHttps && url.username.isEmpty() && url.password.isEmpty() &&
            url.encodedPath == "/" && url.query == null && url.fragment == null
    }?.toString()?.trimEnd('/')
private val json = Gson()
private val backend = OkHttpClient.Builder().followRedirects(false).callTimeout(Duration.ofSeconds(15)).build()
private val resolverSlot = Semaphore(1)
private val resolver = Executors.newSingleThreadExecutor()
private val requestSlots = Semaphore(8)
private val branding = PublicBranding()

private fun readJson(response: okhttp3.Response): com.google.gson.JsonElement {
    if (response.code == 401 || response.code == 403) throw EngineException(401)
    if (!response.isSuccessful) throw EngineException(502)
    val bytes = response.body?.byteStream()?.readNBytes(1_048_577) ?: throw EngineException(502)
    if (bytes.size > 1_048_576) throw EngineException(502)
    return JsonParser.parseString(bytes.decodeToString())
}

private fun owner(exchange: HttpExchange, profile: Int): String {
    val bearer = exchange.requestHeaders.getFirst("Authorization") ?: throw EngineException(401)
    val key = exchange.requestHeaders.getFirst("apikey") ?: throw EngineException(401)
    if (!bearer.startsWith("Bearer ") || bearer.length > 8192 || key.isBlank() || key.length > 8192) throw EngineException(401)
    if (profile !in 1..6) throw EngineException(400)
    val accountBase = configuredHomeAccountBase() ?: throw EngineException(503, "nuvio_account_unavailable")
    fun request(path: String, post: Boolean = false): com.google.gson.JsonElement {
        val builder = Request.Builder().url(accountBase + path).header("Authorization", bearer).header("apikey", key)
        if (post) builder.post("{}".toRequestBody("application/json".toMediaType()))
        return backend.newCall(builder.build()).execute().use(::readJson)
    }
    return verifiedOwner(request("/auth/v1/user").asJsonObject, request("/rest/v1/rpc/sync_pull_profiles", true).asJsonArray, profile)
}

internal fun verifiedOwner(userRow: JsonObject, profiles: com.google.gson.JsonArray, profile: Int): String {
    if (profile !in 1..6) throw EngineException(400)
    val user = userRow.get("id")?.asString?.takeIf { it.isNotBlank() } ?: throw EngineException(401)
    val row = profiles.map { it.asJsonObject }.singleOrNull {
        (it.get("profile_index") ?: it.get("profileIndex"))?.asInt == profile
    } ?: throw EngineException(403)
    val pinFlags = listOfNotNull(row.get("pin_enabled"), row.get("pinEnabled"))
    if (pinFlags.isEmpty() || pinFlags.any { !it.isJsonPrimitive || !it.asJsonPrimitive.isBoolean || it.asBoolean }) throw EngineException(403)
    return "$user/$profile"
}

internal fun verifiedGuestOwner(guest: String?, profile: Int, action: String): String {
    if (profile !in 1..6) throw EngineException(400)
    if (action !in setOf("home", "feed", "search", "search-more", "channel", "playlist", "related", "more", "suggestions", "comments", "replies", "branding")) throw EngineException(403)
    val id = guest?.takeIf { it.matches(Regex("[A-Za-z0-9-]{1,64}")) } ?: throw EngineException(400)
    return "guest:$id/$profile"
}

private fun JsonObject.string(name: String, max: Int): String = get(name)?.takeIf { it.isJsonPrimitive && it.asJsonPrimitive.isString }
    ?.asString?.trim()?.takeIf { it.isNotEmpty() && it.length <= max } ?: throw EngineException(400)

private fun JsonObject.videoId() = string("videoId", 11).takeIf { it.matches(Regex("[A-Za-z0-9_-]{11}")) }
    ?: throw EngineException(400)

internal fun relatedGrouped(args: JsonObject): Boolean {
    val value = args.get("grouped") ?: return false
    if (!value.isJsonPrimitive || !value.asJsonPrimitive.isBoolean) throw EngineException(400)
    return value.asBoolean
}

enum class SearchFilter { ALL, VIDEOS, SHORTS, CHANNELS, LIVE }
internal fun searchFilter(args: JsonObject): SearchFilter? {
    val value = args.get("filter") ?: return null
    if (!value.isJsonPrimitive || !value.asJsonPrimitive.isString) throw EngineException(400)
    return when (value.asString) {
        "all" -> SearchFilter.ALL
        "videos" -> SearchFilter.VIDEOS
        "shorts" -> SearchFilter.SHORTS
        "channels" -> SearchFilter.CHANNELS
        "live" -> SearchFilter.LIVE
        else -> throw EngineException(400)
    }
}

private fun reply(h: HttpExchange, status: Int, body: Any) {
    h.responseHeaders.set("Content-Type", "application/json; charset=utf-8")
    h.responseHeaders.set("Cache-Control", "no-store")
    val bytes = json.toJson(body).toByteArray(Charsets.UTF_8)
    h.sendResponseHeaders(status, bytes.size.toLong())
    h.responseBody.use { it.write(bytes) }
}

fun main() {
    val engine = OneTubeEngine(Path.of(System.getenv("ONETUBE_STATE_DIR") ?: "onetube-state"))
    val bind = System.getenv("ONETUBE_BIND") ?: "127.0.0.1"
    val port = (System.getenv("ONETUBE_PORT") ?: "8099").toInt()
    val nativeEnabled = System.getenv("ONETUBE_NATIVE_ENABLED") == "true"
    if (nativeEnabled) {
        resolverSlot.acquire()
        resolver.execute {
            try { engine.warmPlayback() }
            finally { resolverSlot.release() }
        }
    }
    HttpServer.create(InetSocketAddress(bind, port), 16).apply {
        executor = Executors.newFixedThreadPool(8)
        createContext("/health") { h -> reply(h, 200, mapOf("status" to "ready")); h.close() }
        AccountRoutes.configured().register(this)
        createContext("/onetube/v1") { h ->
            if (!requestSlots.tryAcquire()) { reply(h, 429, mapOf("error" to "busy")); h.close(); return@createContext }
            try {
                if (h.requestMethod != "POST") throw EngineException(405)
                val bytes = h.requestBody.use { it.readNBytes(4097) }
                if (bytes.size > 4096) throw EngineException(413)
                val args = runCatching { JsonParser.parseString(bytes.decodeToString()).asJsonObject }.getOrElse { throw EngineException(400) }
                val profile = runCatching { args.get("profile").asInt }.getOrElse { throw EngineException(400) }
                val path = h.requestURI.path
                val guest = path.startsWith("/onetube/v1/guest/")
                val action = path.removePrefix(if (guest) "/onetube/v1/guest/" else "/onetube/v1/")
                if (!nativeEnabled && action in setOf("resolve", "segments")) throw EngineException(403)
                if (!guest && action in setOf("comments", "replies", "branding")) throw EngineException(403)
                val user = if (guest) verifiedGuestOwner(h.requestHeaders.getFirst("X-OneTube-Guest"), profile, action)
                    else owner(h, profile)
                if (action == "branding") {
                    if (!guest) throw EngineException(403)
                    val list = args.get("ids")?.takeIf { it.isJsonArray }?.asJsonArray ?: throw EngineException(400)
                    if (list.size() !in 1..6) throw EngineException(400)
                    val ids = list.map { it.takeIf { item -> item.isJsonPrimitive && item.asJsonPrimitive.isString }?.asString ?: throw EngineException(400) }
                    reply(h, 200, branding.lookup(user, ids))
                    return@createContext
                }
                if (!resolverSlot.tryAcquire(if (action == "comments" || action == "replies") 0 else 2, TimeUnit.SECONDS)) throw EngineException(429)
                val searchCompletion = SearchCompletion()
                val resolution = CompletableFuture.supplyAsync({
                    try {
                        when (action) {
                            "home" -> engine.home(user)
                            "feed" -> engine.feed(user, args.string("section", 16))
                            "search" -> engine.search(user, args.string("query", 120), searchFilter(args))
                            "search-more" -> engine.searchMore(user, args.string("continuation", 40), args.string("query", 120), searchFilter(args) ?: throw EngineException(400), args.get("shelf")?.takeIf { it.isJsonPrimitive && it.asJsonPrimitive.isNumber && it.toString().matches(Regex("[0-9]{1,2}")) }?.asInt?.takeIf { it in 0..19 } ?: throw EngineException(400), searchCompletion)
                            "channel" -> engine.channel(user, args.string("channelId", 24).takeIf { it.matches(Regex("UC[A-Za-z0-9_-]{22}")) } ?: throw EngineException(400))
                            "playlist" -> engine.playlist(user, args.string("playlistId", 100).takeIf { it.matches(Regex("[A-Za-z0-9_-]+")) } ?: throw EngineException(400))
                            "related" -> engine.related(user, args.videoId(), grouped = guest && relatedGrouped(args))
                            "more" -> engine.more(user, args.string("continuation", 40))
                            "comments", "replies" -> engine.comments(user, args.videoId(), args.string("sort", 6), action == "replies", args.get("cursor")?.let { args.string("cursor", 40) })
                            "suggestions" -> engine.suggestions(args.string("query", 120))
                            "resolve" -> engine.resolve(args.videoId(), args.get("maxHeight")?.asInt?.takeIf { it in 144..2160 } ?: 1080)
                            "segments" -> engine.segments(args.videoId())
                            else -> throw EngineException(404)
                        }
                    } finally { resolverSlot.release() }
                }, resolver)
                // The native client has a 60-second overall HTTP deadline. The engine is a
                // singleton, so retain its slot until the underlying call actually finishes.
                val value = try {
                    resolution.get(25, TimeUnit.SECONDS)
                } catch (_: TimeoutException) {
                    if (action == "search-more") searchCompletion.timeoutOrResult() ?: throw EngineException(503)
                    else throw EngineException(503)
                } catch (e: ExecutionException) {
                    throw (e.cause as? EngineException ?: EngineException(502))
                }
                if (guest && action in setOf("home", "feed", "search", "search-more") && value is Page) branding.remember(user, value)
                reply(h, 200, value)
            } catch (e: EngineException) {
                reply(h, e.status, mapOf("error" to e.reason))
            } catch (_: Exception) {
                // Never log provider URLs, query strings, authorization headers or cookies.
                reply(h, 502, mapOf("error" to "OneTube provider unavailable"))
            } finally { h.close(); requestSlots.release() }
        }
        start()
    }
    println("OneTube engine trial listening on configured endpoint")
}
