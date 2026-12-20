package home.nuvio.onetube

import com.liskovsoft.googlecommon.common.helpers.RetrofitHelper
import com.liskovsoft.googlecommon.common.helpers.RetrofitHelper.PublicPlaybackException
import com.sun.net.httpserver.HttpServer
import okhttp3.ResponseBody
import org.junit.jupiter.api.Test
import retrofit2.Call
import retrofit2.Retrofit
import retrofit2.http.GET
import java.net.InetSocketAddress
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicInteger
import kotlin.test.assertEquals
import kotlin.test.assertFailsWith
import kotlin.test.assertTrue

class PublicPlaybackDeadlineTest {
    interface LocalApi {
        @GET("denied") fun denied(): Call<ResponseBody>
        @GET("slow") fun slow(): Call<ResponseBody>
        @GET("ok") fun ok(): Call<ResponseBody>
    }

    @Test
    fun terminalStatusIsPreservedAndDeadlineScopeDoesNotLeak() {
        val requests = AtomicInteger()
        val server = HttpServer.create(InetSocketAddress("127.0.0.1", 0), 8)
        server.createContext("/denied") { h ->
            requests.incrementAndGet()
            h.sendResponseHeaders(403, -1)
            h.close()
        }
        server.createContext("/ok") { h ->
            val bytes = "ok".toByteArray()
            h.sendResponseHeaders(200, bytes.size.toLong())
            h.responseBody.use { it.write(bytes) }
        }
        server.createContext("/slow") { h ->
            Thread.sleep(1_500L)
            runCatching { h.sendResponseHeaders(200, -1) }
            h.close()
        }
        server.start()
        try {
            val api = Retrofit.Builder().baseUrl("http://127.0.0.1:${server.address.port}/").build().create(LocalApi::class.java)
            val refused = assertFailsWith<PublicPlaybackException> {
                RetrofitHelper.withPublicPlaybackDeadline(System.nanoTime() + TimeUnit.SECONDS.toNanos(3)) {
                    RetrofitHelper.getResponse(api.denied())
                }
            }
            assertEquals(403, refused.status)
            assertEquals(1, requests.get())
            val started = System.nanoTime()
            val timeout = assertFailsWith<PublicPlaybackException> {
                RetrofitHelper.withPublicPlaybackDeadline(started + TimeUnit.MILLISECONDS.toNanos(200)) {
                    RetrofitHelper.getResponse(api.slow())
                }
            }
            assertEquals(0, timeout.status)
            assertTrue(TimeUnit.NANOSECONDS.toMillis(System.nanoTime() - started) < 1_200)
            RetrofitHelper.getResponse(api.ok())!!.body()!!.use { assertEquals("ok", it.string()) }
        } finally { server.stop(0) }
    }
}
