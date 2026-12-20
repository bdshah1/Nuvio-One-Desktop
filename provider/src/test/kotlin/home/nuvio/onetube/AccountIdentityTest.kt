package home.nuvio.onetube

import com.google.gson.JsonArray
import com.google.gson.JsonObject
import com.google.gson.JsonParser
import org.junit.jupiter.api.Test
import java.net.URI
import java.util.UUID
import kotlin.test.assertEquals
import kotlin.test.assertFailsWith
import kotlin.test.assertFalse
import kotlin.test.assertNull
import kotlin.test.assertTrue

class AccountIdentityTest {
    @Test fun verifiesImmutableProfileUuidAndPin() {
        val uid = UUID.randomUUID()
        val profile = UUID.randomUUID()
        val user = jsonObject("id" to uid.toString())
        fun profiles(pin: Boolean) = JsonArray().apply { add(jsonObject("id" to profile.toString(), "user_id" to uid.toString(), "profile_index" to 2, "pin_enabled" to pin)) }
        assertEquals(AccountOwnerKey(uid, 2, profile), verifyAccountProfile(user, profiles(false), 2, profile))
        assertEquals(403, assertFailsWith<EngineException> { verifyAccountProfile(user, profiles(false), 2, UUID.randomUUID()) }.status)
        assertEquals(403, assertFailsWith<EngineException> { verifyAccountProfile(user, profiles(true), 2, profile) }.status)
    }

    @Test fun accountListKeepsBrandAndVerifiedPrimaryDistinct() {
        val input = JsonParser.parseString("""{"contents":[{"accountSectionListRenderer":{"contents":[{"accountItemSectionRenderer":{"contents":[
            {"accountItem":{"accountName":{"simpleText":"Primary"}}},
            {"accountItem":{"accountName":{"runs":[{"text":"Brand"}]},"serviceEndpoint":{"selectActiveIdentityEndpoint":{"supportedTokens":[{"pageIdToken":{"pageId":"8899"}}]}}}},
            {"accountItem":{"accountName":{"simpleText":"Unsafe"},"serviceEndpoint":{"selectActiveIdentityEndpoint":{"supportedTokens":[{"pageIdToken":{"pageId":"bad value"}}]}}}}
            ]}}]}}]}""").asJsonObject
        val list = parseAccountIdentities(input, "123456789012345678901")
        assertEquals(listOf("yt-primary:subject_123456789012345678901", "yt-page:8899"), list.map { it.id })
        assertEquals(listOf("yt-page:8899"), parseAccountIdentities(input, null).map { it.id })
    }

    @Test fun validatesActivationAndThumbnailAllowLists() {
        assertTrue(validActivationUrl("https://yt.be/activate"))
        assertFalse(validActivationUrl("https://yt.be.evil.test/activate"))
        assertFalse(validActivationUrl("https://yt.be/activate?redirect=evil"))
        assertNull(safeAccountThumbnail("https://localhost/avatar"))
        assertEquals("https://i.ytimg.com/a", safeAccountThumbnail("//i.ytimg.com/a"))
        assertEquals("yt-page:8899", parseLinkIdentity("""{"id":"yt-page:8899","name":"Brand"}"""))
        assertFailsWith<EngineException> { parseLinkIdentity("""{"id":"legacy"}""") }
    }

    @Test fun publicTVConfigUsesOnlyValidatedSameHostScripts() {
        val page = URI("https://www.youtube.com/tv")
        assertEquals("https://www.youtube.com/s/player/sample.js", tvConfigurationScript(page, """<script id="base-js" src="/s/player/sample.js">""")?.toString())
        assertEquals("https://www.youtube.com/s/player/sample.js", tvConfigurationScript(page, """<script src='/s/player/sample.js' defer id='base-js'>""")?.toString())
        assertNull(tvConfigurationScript(page, """<script id="base-js" src="https://evil.example/s/player/base.js">"""))
        assertNull(tvConfigurationScript(page, """<script id="base-js" src="/other/script.js">"""))
        val fixture = parseTVClientConfiguration("""clientId:"fixture.apps.googleusercontent.com",clientSecret:"dummyValue123"""")
        assertEquals("fixture.apps.googleusercontent.com", fixture?.clientId)
        assertEquals("dummyValue123", fixture?.clientSecret)
        assertEquals("dummy-Value", parseTVClientConfiguration("""'clientId' : 'fixture.apps.googleusercontent.com', '$' : 'dummy-Value'""")?.clientSecret)
        assertFalse(fixture.toString().contains("dummyValue123"))
    }

    @Test fun membershipRendererOnlyReturnsUnambiguousEditableOptions() {
        val data = JsonParser.parseString("""{"contents":[{"addToPlaylistRenderer":{"playlists":[
            {"playlistAddToOptionRenderer":{"playlistId":"WL","title":{"simpleText":"Watch Later"},"containsSelectedVideos":"NONE"}},
            {"playlistAddToOptionRenderer":{"playlistId":"PLabc","title":{"simpleText":"Example"},"containsSelectedVideos":"ALL"}},
            {"playlistAddToOptionRenderer":{"playlistId":"PLambiguous","title":{"simpleText":"Unknown"},"containsSelectedVideos":"SOME"}}
            ]}}]}""").asJsonObject
        assertEquals(listOf(PlaylistMembership("WL","Watch Later",false),PlaylistMembership("PLabc","Example",true)),parsePlaylistMembership(data))
        assertFailsWith<EngineException> { parsePlaylistMembership(JsonObject()) }
    }
}
