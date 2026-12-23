package home.nuvio.onetube

import com.liskovsoft.mediaserviceinterfaces.data.CommentGroup
import java.util.UUID

internal data class PublicComment(val author: String, val message: String, val avatar: String?, val published: String?,
                                  val likes: String?, val replyCount: String?, val replies: String?)
internal data class PublicCommentsPage(val items: List<PublicComment>, val continuation: String?)

/** Only called inside the single engine resolver. Opaque cursors never leave this namespace. */
internal class PublicComments(private val now: () -> Long = System::currentTimeMillis) {
    private data class Handle(val owner: String, val video: String, val sort: String, val reply: Boolean, val token: String, val expires: Long)
    private val handles = linkedMapOf<String, Handle>()
    private fun clean() { handles.entries.removeIf { it.value.expires <= now() } }
    private fun token(value: String?) = value?.takeIf { it.isNotEmpty() && it.length <= 16384 && it.all { c -> c.code in 33..126 && c != '\"' && c != '\\' } }
    private fun mint(owner: String, video: String, sort: String, reply: Boolean, value: String?): String? {
        val upstream = token(value) ?: return null
        clean()
        while (handles.values.count { it.owner == owner } >= 16) handles.entries.firstOrNull { it.value.owner == owner }?.let { handles.remove(it.key) }
        while (handles.size >= 1024) handles.remove(handles.keys.first())
        return UUID.randomUUID().toString().also { handles[it] = Handle(owner, video, sort, reply, upstream, now()+300_000L) }
    }
    fun read(owner: String, video: String, sort: String, reply: Boolean, cursor: String?,
             initial: () -> String?, fetch: (String) -> CommentGroup?): PublicCommentsPage {
        clean()
        if (sort !in setOf("top", "newest")) throw EngineException(400, "invalid_sort")
        val handle = cursor?.let { handles[it] ?: throw EngineException(404, "continuation_not_found") }
        if (reply && handle == null) throw EngineException(400, "invalid_request")
        if (handle != null && (handle.owner != owner || handle.video != video || handle.sort != sort || handle.reply != reply))
            throw EngineException(404, "continuation_not_found")
        val upstream = handle?.token ?: token(initial()) ?: return PublicCommentsPage(emptyList(), null)
        val group = fetch(upstream) ?: throw EngineException(502, "comments_unavailable")
        // Consume only after a successful upstream page. Reserve its slot before minting replacements.
        if (cursor != null) handles.remove(cursor)
        var replyHandles = 0
        val items = group.comments.orEmpty().filterNotNull().filter { !it.message.isNullOrBlank() }.take(20).map {
            PublicComment(it.authorName.orEmpty().take(200), it.message.orEmpty().take(4000), safeAccountThumbnail(it.authorPhoto),
                it.publishedDate?.take(100), it.likeCount?.take(100), it.replyCount?.take(100),
                if (!reply && replyHandles < 15) mint(owner, video, sort, true, it.nestedCommentsKey)?.also { replyHandles++ } else null)
        }
        return PublicCommentsPage(items, mint(owner, video, sort, reply, group.nextCommentsKey))
    }
}
