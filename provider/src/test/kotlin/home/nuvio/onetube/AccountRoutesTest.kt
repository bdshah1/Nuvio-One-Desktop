package home.nuvio.onetube

import com.google.gson.JsonObject
import com.google.gson.JsonParser
import com.sun.net.httpserver.HttpServer
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.RequestBody.Companion.toRequestBody
import org.junit.jupiter.api.Test
import java.net.InetSocketAddress
import java.util.UUID
import kotlin.test.assertEquals

class AccountRoutesTest {
    @Test fun accountHttpRouteVerifiesProfileAndReportsDisabledWithoutGoogleAccess() {
        val userId = UUID.randomUUID()
        val profileId = UUID.randomUUID()
        var pin = false
        var linkUnavailable = false
        val home = HttpServer.create(InetSocketAddress("127.0.0.1", 0), 8)
        val provider = HttpServer.create(InetSocketAddress("127.0.0.1", 0), 8)
        home.createContext("/") { exchange ->
            val authorized = exchange.requestHeaders.getFirst("Authorization") == "Bearer fixture" &&
                exchange.requestHeaders.getFirst("apikey") == "fixture"
            val body = if (!authorized) "{}" else when (exchange.requestURI.path) {
                "/auth/v1/user" -> """{"id":"$userId"}"""
                "/rest/v1/rpc/sync_pull_profiles" -> """[{"id":"$profileId","user_id":"$userId","profile_index":1,"pin_enabled":$pin}]"""
                "/rest/v1/rpc/sync_pull_profile_settings_blob" -> """[{"settings_json":{"features":{}}}]"""
                else -> "{}"
            }
            val bytes = body.toByteArray()
            exchange.sendResponseHeaders(if (!authorized) 401 else if (linkUnavailable && exchange.requestURI.path.contains("settings_blob")) 503 else 200, bytes.size.toLong())
            exchange.responseBody.use { it.write(bytes) }
        }
        home.start()
        AccountRoutes(AccountService(null), false, "http://127.0.0.1:${home.address.port}").register(provider)
        provider.start()
        try {
            val http = OkHttpClient()
            fun post(action: String, body: JsonObject, authenticate: Boolean = true): Pair<Int, JsonObject> {
                val request = Request.Builder().url("http://127.0.0.1:${provider.address.port}/onetube/v1/account/$action")
                    .post(body.toString().toRequestBody("application/json".toMediaType()))
                    .apply { if (authenticate) header("Authorization", "Bearer fixture").header("apikey", "fixture") }.build()
                return http.newCall(request).execute().use {
                    assertEquals("private, no-store", it.header("Cache-Control"))
                    it.code to JsonParser.parseString(it.body!!.string()).asJsonObject
                }
            }
            val args = jsonObject("profile" to 1, "profileUuid" to profileId.toString())
            assertEquals(401, post("status", args, false).first)
            val (statusCode, status) = post("status", args)
            assertEquals(200, statusCode)
            assertEquals("disabled", status.text("status"))
            assertEquals(false, status.obj("capabilities")?.get("browse")?.asBoolean)
            assertEquals(503, post("begin", args).first)
            val wrongProfile = jsonObject("profile" to 1, "profileUuid" to UUID.randomUUID().toString())
            assertEquals(403, post("status", wrongProfile).first)
            pin = true
            assertEquals(403, post("status", args).first)
            linkUnavailable = true
            val (revocationCode, revocation) = post("history-consent", jsonObject("profile" to 1, "profileUuid" to profileId.toString(), "enabled" to false))
            assertEquals(200, revocationCode)
            assertEquals(false, revocation.get("historyConsent").asBoolean)
            assertEquals(null, revocation.get("identity"))
            assertEquals(200, post("disconnect", args).first)
            assertEquals(403, post("disconnect", wrongProfile).first)
            pin = false
            assertEquals(502, post("status", args).first)
            linkUnavailable = false
            assertEquals(404, post("arbitrary_request", args).first)
        } finally {
            provider.stop(0)
            home.stop(0)
        }
    }
}
