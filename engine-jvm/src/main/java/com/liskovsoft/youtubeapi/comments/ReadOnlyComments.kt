package com.liskovsoft.youtubeapi.comments

import com.liskovsoft.googlecommon.common.helpers.RetrofitHelper
import com.liskovsoft.mediaserviceinterfaces.data.CommentGroup
import com.liskovsoft.youtubeapi.comments.impl.CommentGroupImpl

/** One synchronous public page; callers own deadline and serialize engine access. */
object ReadOnlyComments {
    private val api = RetrofitHelper.create(CommentsApi::class.java)
    fun page(token: String): CommentGroup? {
        val result = RetrofitHelper.get(api.getComments(CommentsApiParams.getCommentsQuery(token)), false) ?: return null
        val contents = result.continuationContents
        require(contents != null && (contents.itemSectionContinuation != null || contents.commentThreadContinuation != null || contents.commentRepliesContinuation != null)) { "Unsupported comments response" }
        return CommentGroupImpl(result)
    }
}
