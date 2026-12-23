package home.nuvio.onetube

import com.liskovsoft.mediaserviceinterfaces.data.CommentGroup
import com.liskovsoft.mediaserviceinterfaces.data.CommentItem
import org.junit.jupiter.api.Test
import kotlin.test.*

class PublicCommentsTest {
    private var now = 1000L
    private val service = PublicComments { now }
    private fun item() = object : CommentItem {
        override fun getId() = "comment"
        override fun getMessage() = "<script>plain text</script>"
        override fun getAuthorName() = "Author"
        override fun getAuthorPhoto() = "https://evil.example/avatar"
        override fun getPublishedDate(): String? = null
        override fun getNestedCommentsKey() = "reply-token"
        override fun getLikeActionKey(): String? = null
        override fun getDislikeActionKey(): String? = null
        override fun isLiked() = false
        override fun getLikeCount(): String? = null
        override fun getReplyCount() = "2"
        override fun isEmpty() = false
    }
    private fun page(next: String? = "next-token") = object : CommentGroup {
        override fun getComments() = listOf(item())
        override fun getNextCommentsKey() = next
    }
    @Test fun cursorsAreOpaqueScopedAndSingleUse() {
        val first = service.read("guest/1", "11111111111", "top", false, null, { "initial-token" }, { page() })
        assertEquals("<script>plain text</script>", first.items.single().message)
        assertNull(first.items.single().avatar)
        val next = assertNotNull(first.continuation)
        assertEquals(404, assertFailsWith<EngineException> { service.read("other/1", "11111111111", "top", false, next, { null }, { page() }) }.status)
        assertEquals(404, assertFailsWith<EngineException> { service.read("guest/1", "22222222222", "top", false, next, { null }, { page() }) }.status)
        assertEquals(404, assertFailsWith<EngineException> { service.read("guest/1", "11111111111", "newest", false, next, { null }, { page() }) }.status)
        service.read("guest/1", "11111111111", "top", false, next, { null }, { page(null) })
        assertEquals(404, assertFailsWith<EngineException> { service.read("guest/1", "11111111111", "top", false, next, { null }, { page() }) }.status)
    }
    @Test fun repliesRequireTheirOwnHandleAndExpire() {
        val first = service.read("guest/1", "11111111111", "top", false, null, { "initial-token" }, { page() })
        val reply = assertNotNull(first.items.single().replies)
        assertEquals(404, assertFailsWith<EngineException> { service.read("guest/1", "11111111111", "top", false, reply, { null }, { page() }) }.status)
        now += 300_000
        assertEquals(404, assertFailsWith<EngineException> { service.read("guest/1", "11111111111", "top", true, reply, { null }, { page() }) }.status)
    }
    @Test fun failedReadsDoNotConsumeHandle() {
        val first = service.read("g", "11111111111", "top", false, null, { "initial-token" }, { page() })
        val next = assertNotNull(first.continuation)
        assertFailsWith<EngineException> { service.read("g", "11111111111", "top", false, next, { null }, { null }) }
        assertEquals(1, service.read("g", "11111111111", "top", false, next, { null }, { page(null) }).items.size)
    }
}
