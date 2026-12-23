package com.liskovsoft.youtubeapi.search;

import com.liskovsoft.youtubeapi.common.helpers.PostDataHelper;
import com.google.gson.Gson;

public class SearchApiHelper {
    private static final String CONTINUATION_SEARCH = "\"continuation\":\"%s\"";

    public static String getSearchQuery(String searchText) {
        return getSearchQuery(searchText, -1);
    }

    public static String getSearchQuery(String searchText, int options) {
        String params = SearchFilterHelper.toParams(options);
        String search = searchFields(searchText, params);
        return PostDataHelper.createQueryTV(search);
    }

    public static String searchFields(String searchText, String params) {
        return "\"query\":" + new Gson().toJson(searchText) + (params != null ? ",\"params\":" + new Gson().toJson(params) : "");
    }

    /**
     * Get data param for the next search
     * @param nextPageKey SearchResult#getNextPageKey()
     * @return data param
     */
    public static String getContinuationQuery(String nextPageKey) {
        String continuation = String.format(CONTINUATION_SEARCH, nextPageKey);
        return PostDataHelper.createQueryTV(continuation);
    }

}
