# Shape spec for mocking the real Meta Marketing API and Google Ads API (researched 2026-12-04)

All facts below come from official pages I fetched today. Anything marked **[UNCONFIRMED]** I could not find in an official doc, so verify it on the first real call. Two findings change the design:

- **Google sunset developer tokens on 9 Sep 2026.** The `developer-token` header is now optional and ignored, and access levels now belong to your Google Cloud project.
- **Meta's sandbox account cannot create ads or ad creatives.** Campaigns and ad sets work. Whether it returns insights depends on which Meta page you read (see A2).

---

## PART A: Meta Marketing API (Graph API)

### A1. Version and base URL
- The latest version is **v27.0**, released 4 Nov 2026 for both Graph API and Marketing API. v26.0 came out 29 Jul 2026. Marketing API v24.0 expired on 6 Oct 2026. https://developers.facebook.com/docs/graph-api/changelog
- Base URL: `https://graph.facebook.com/v27.0/…`. The ad set reference examples use v27.0. https://developers.facebook.com/docs/marketing-api/reference/ad-campaign/
- Calls without a version go to the **oldest** available version, so always pin one. https://developers.facebook.com/docs/graph-api/overview
- Mock env var: `META_GRAPH_BASE=https://graph.facebook.com/v27.0`

### A2. Sandbox ad account
- **How to create it:** open the App Dashboard, add the Marketing API product, then go to **Quickstart** in the left menu and click **Create Sandbox Ad Account**. Pick a Facebook Page and tick its checkbox before clicking Create. You can generate new tokens and update the sandbox later under **Tools** in the left menu. https://developers.facebook.com/documentation/development/create-an-app/marketing-api-use-cases.md
- **Limit:** one sandbox account per app, whatever the access tier. Ads can only be managed through API calls, not Ads Manager. https://developers.facebook.com/blog/post/2023/06/21/marketing-api-sandbox-capability-now-re-enabled/
- **What it can hold:** no payment method is needed and ads never run. "In sandbox mode you cannot create ads or ad creative." Campaigns and ad sets can be created. https://developers.facebook.com/docs/marketing-api/best-practices
- **Insights (the docs conflict):**
  - The 2023 blog says "Insights API is currently not supported" in sandbox.
  - The current use-cases page says "You can create reports with mock ad performance data."
  - **[UNCONFIRMED]** Mock both cases: an empty `{"data":[]}` and an error.
- **Token:** in Quickstart, click **Generate Access Token**, pick permissions, then **Get Token**. "This token is valid for 2 months." Every Marketing API use case needs `ads_management` and `ads_read`. (use-cases page above)
- **Token types:** the blog says either a user access token or a system-user token works for sandbox testing.
- **Token lifetimes:** short-lived user tokens last about 1–2 hours and long-lived ones about 60 days. System-user tokens "do not expire based on time," though they can still be invalidated. https://developers.facebook.com/docs/facebook-login/guides/access-tokens
- **Graph API Explorer route:** use the Meta App dropdown, then the User or Page dropdown, then the Permissions dropdown, then Get/Generate Access Token. The info icon shows the token's details. https://developers.facebook.com/docs/graph-api/guides/explorer
- **Access tiers:** "Limited access (default)" and "Full access (after App Review)". https://developers.facebook.com/docs/marketing-api/get-started/authorization

### A3. Requests and responses
**How to send the token and parameters:**
- The docs pass the token as the `access_token` query or form parameter. The official examples send POSTs as multipart form (`curl -F`) with JSON-encoded values such as `targeting` and `special_ad_categories=[]`.
- **[UNCONFIRMED]** JSON request bodies and the `Authorization: Bearer` header. No official page I fetched mentions either, so the mock should accept form, query and body.

**GET `/act_{id}/adsets?fields=id,name,status,effective_status,daily_budget,campaign_id`**
- Response: `{"data":[AdSet…], "paging":{…}, "summary":{…}}`. `summary` appears only when requested, and its default field is `total_count`. https://developers.facebook.com/docs/marketing-api/reference/ad-account/adsets/
- **Field types:**
  - `id` and `campaign_id` are numeric strings.
  - `daily_budget` is a numeric **string** in the account's currency, in minor units.
  - `status` is one of ACTIVE, PAUSED, DELETED, ARCHIVED.
  - `effective_status` is one of ACTIVE, PAUSED, DELETED, CAMPAIGN_PAUSED, ARCHIVED, IN_PROCESS, WITH_ISSUES.
  - Source: ad set reference above.

**GET `/{adset_id}?fields=…`** returns the same fields as a bare object, with no `data` wrapper.

**POST `/{adset_id}`** with `status=PAUSED` or `status=ACTIVE`
- On update, `status` accepts ACTIVE, PAUSED, DELETED or ARCHIVED. Only ACTIVE and PAUSED are allowed on create.
- The delete and update return type is `{"success": true}`. DELETE `/{adset_id}` is documented with `Struct {success: bool}`, and I am mocking update the same way. **[UNCONFIRMED in the fetched update section text]**

**POST `/act_{id}/campaigns`** (to seed a sandbox campaign)
- Documented example: `name`, `objective=OUTCOME_TRAFFIC`, `status=PAUSED`, `special_ad_categories=[]` (the only field marked **[required]**), and `is_adset_budget_sharing_enabled=0`. https://developers.facebook.com/docs/marketing-api/reference/ad-account/campaigns/
- **Since v24,** if you don't set a campaign budget you must send `is_adset_budget_sharing_enabled` as True or False. Otherwise you get error **4834011**: "Must specify True or False in is_adset_budget_sharing_enabled field." https://developers.facebook.com/documentation/ads-commerce/marketing-api/bidding/guides/adset-budget-sharing
- Objectives: OUTCOME_APP_PROMOTION, OUTCOME_AWARENESS, OUTCOME_ENGAGEMENT, OUTCOME_LEADS, OUTCOME_SALES, OUTCOME_TRAFFIC.
- Documented return: `{id: numeric string, success: bool}`. **[UNCONFIRMED]** In practice the response is often just `{"id":"…"}`, so the mock should return `id`.

**POST `/act_{id}/adsets`**
- **Fields:**
  - `name` (required).
  - `campaign_id`.
  - `daily_budget` or `lifetime_budget`, greater than 0. `lifetime_budget` needs `end_time`.
  - `targeting`, where "countries" is required, e.g. `{"geo_locations":{"countries":["US"]}}`.
  - `billing_event`, e.g. LINK_CLICKS.
  - `optimization_goal`, e.g. LINK_CLICKS.
  - `bid_amount`, required if `bid_strategy` is LOWEST_COST_WITH_BID_CAP or COST_CAP.
  - `status`, ACTIVE or PAUSED.
  - `start_time`.
- Return: `{id, success}`.
- Source: ad sets reference above.
- **[UNCONFIRMED]** The docs don't mark `billing_event` or `optimization_goal` as required, but always send them.

**GET `/act_{id}/insights`**
- Shape: `{"data":[{"account_id","campaign_id","impressions":"361324","spend":"5339.5","date_start":"2025-03-14","date_stop":"2025-04-12"}],"paging":{"cursors":{"before","after"}}}`.
- Metric values are **strings**, and the default range is about the last 30 days. https://developers.facebook.com/docs/marketing-api/insights

### A4. Errors
- **Envelope:** `{"error":{"message","type":"OAuthException","code":190,"error_subcode":460,"error_user_title","error_user_msg","fbtrace_id"}}`. https://developers.facebook.com/docs/graph-api/guides/error-handling
- `is_transient` and `error_data.blame_field_specs` appear in the Marketing API error examples. https://developers.facebook.com/docs/marketing-api/error-reference/
- **HTTP status:** no official page states it. Meta's 2011 blog says expired-token and permission errors come back as **HTTP 400**, and Meta advises handling errors by code only. https://developers.facebook.com/blog/post/2011/05/13/how-to--handle-expired-access-tokens/
  - **[UNCONFIRMED]** Use 400 for all errors in the mock.

| Code (subcode) | Meaning | Source |
|---|---|---|
| 190 | Invalid OAuth 2.0 access token | error-reference |
| 190 (463) | Token expired | error-handling |
| 190 (467) | Invalid access token | error-handling |
| 200 | Permission error | error-reference |
| 10 | App has no permission for this action | error-reference |
| 294 | Managing ads needs the `ads_management` extended permission | error-reference |
| 100 | Invalid parameter | error-reference |
| 100 (33) | "Unsupported post request". This is the nonexistent-object or wrong-ID case. | error-reference |
| 4 | App request limit reached | rate-limiting |
| 17 | User request limit reached | rate-limiting |
| 17 (2446079) | Ad account API-level limit | rate-limiting |
| 32 | Pages API limit | rate-limiting |
| 613 | Custom rate limit | rate-limiting |
| 613 (1487742) | Ad account limit | rate-limiting |
| 613 (5044001) | QPS limit on create/edit calls | rate-limiting |
| 613 (1487632) | Ad set budget-change limit | rate-limiting |
| 80004 (2446079) | Ads Management BUC limit. Example message: "(#80004) There have been too many calls to this ad-account. Wait a bit and try again." | rate-limiting |
| 80000 | Ads Insights BUC limit | rate-limiting |

Rate-limiting sources:
- https://developers.facebook.com/docs/graph-api/overview/rate-limiting
- https://developers.facebook.com/docs/marketing-api/overview/rate-limiting

**Rate-limit headers** (Graph rate-limiting page above):
- `x-app-usage: {"call_count":28,"total_time":25,"total_cputime":25}`. Values are percentages.
- `x-ad-account-usage: {"acc_id_util_pct":9.67,"reset_time_duration":100,"ads_api_access_tier":"standard_access"}`
- `x-business-use-case-usage: {"<business-object-id>":[{"type":"ads_management","call_count":95,"total_cputime":20,"total_time":20,"estimated_time_to_regain_access":0,"ads_api_access_tier":"development_access"}]}`. It holds up to 32 objects. `type` is one of ads_insights, ads_management, custom_audience, instagram, leadgen, messenger, pages.
- `x-fb-ads-insights-throttle` carries `app_id_util_pct`, `acc_id_util_pct` and `ads_api_access_tier`.
- **Hourly quotas:** Limited (development) access gets ads_management 300 and ads_insights 600. Full access gets 100000 and 190000. (Marketing API rate-limiting page)

### A5. Pagination
- Shape: `{"data":[…],"paging":{"cursors":{"before":"…","after":"…"},"previous":"<url>","next":"<url>"}}`.
- If `next` is missing, it is the last page.
- `limit` is a maximum, and a page may return fewer items.
- Don't store cursors.
- https://developers.facebook.com/docs/graph-api/results

---

## PART B: Google Ads API

### B1. Version and base URL
- The latest is **v26**: v26 came out 14 Oct 2026, v26.1 on 28 Oct and v26.2 on 11 Nov. v26 sunsets in Nov 2027. v27 is due in Jan 2027.
- The REST path uses the major version only, `/v26`. Minor versions can't be called directly.
- Base URL: `https://googleads.googleapis.com/v26/`
- https://developers.google.com/google-ads/api/docs/sunset-dates

### B2. Test accounts and authentication
- **Creating test accounts:**
  - Click "Create a test manager account" while signed in with a Google account that isn't linked to a production manager.
  - Inside it, go to **Accounts** and then **Create new account**. Client accounts created there are test accounts automatically.
  - A test hierarchy holds up to 50 accounts.
  - Test accounts can't serve ads, and "impressions, conversions, or cost data are empty."
  - They can't test bid simulations, conversion uploads or billing.
  - https://developers.google.com/google-ads/api/docs/best-practices/test-accounts
- **Access is immediate:** once you enable the Google Ads API in a Cloud project, that project has **Test** access. Test access reaches test accounts only, at 15,000 operations a day. The other levels are Explorer, Basic and Standard. https://developers.google.com/google-ads/api/docs/api-policy/access-levels
- **Developer tokens:** "We are sunsetting developer tokens." Sending one is "optional and ignored by the API servers," and a future major version will reject them. Access is now managed on the Cloud Console's Google Ads API Overview page. https://developers.google.com/ads/blog/posts/2026/09/new-onboarding-experience-for-google-ads-api
  - The mock should accept `developer-token` but must not depend on it.
- **OAuth:**
  - Scope: `https://www.googleapis.com/auth/adwords`.
  - Header: `Authorization: Bearer <access_token>`.
  - `login-customer-id` is needed only when you authenticate as a manager account. For a test client reached through the test manager, set it to the manager's 10-digit ID.
  - Sources: https://developers.google.com/google-ads/api/rest/auth and the test-accounts page.
  - Headers in the official curl examples: `Content-Type: application/json`, `login-customer-id`, `Authorization: Bearer`. https://developers.google.com/google-ads/api/rest/examples

### B3. Requests and responses
**Search: `POST /v26/customers/{cid}/googleAds:search`**
- Body: `{"query":"SELECT ad_group.id, ad_group.name, ad_group.status, campaign.id FROM ad_group WHERE ad_group.status != 'REMOVED'","pageToken":"…"}`
- Response: `{"results":[…GoogleAdsRow…],"nextPageToken":"…","fieldMask":"adGroup.id,adGroup.name,adGroup.status,campaign.id"}`. Response field names are camelCase.
- Pages are a fixed 10,000 rows. `nextPageToken` is present only when more rows exist.
- `searchStream` returns the whole result as a **JSON array of batches** and takes no `pageToken`.
- https://developers.google.com/google-ads/api/rest/common/search
- The response may also carry `totalResultsCount`, `summaryRow`, `queryResourceConsumption` and `metricAttributes[]`. https://developers.google.com/google-ads/api/reference/rpc/v26/SearchGoogleAdsResponse
- **[UNCONFIRMED, my inference from the proto3 JSON mapping]** A row looks like `{"adGroup":{"resourceName":"customers/123/adGroups/456","id":"456","name":"…","status":"PAUSED"}}`, with int64 IDs as strings and enums as names (ENABLED, PAUSED, REMOVED).

**Mutate: `POST /v26/customers/{cid}/adGroups:mutate`**
- The path follows the documented `…/campaigns:mutate` pattern. https://developers.google.com/google-ads/api/rest/common/mutate
- Body:
  ```json
  {"operations":[{"update":{"resourceName":"customers/{cid}/adGroups/{id}","status":"PAUSED"},"updateMask":"status"}],
   "partialFailure":false,"validateOnly":false,"responseContentType":"RESOURCE_NAME_ONLY"}
  ```
  - `partialFailure` defaults to false, which runs everything as one transaction.
  - `validateOnly` "validated but not executed. Only errors are returned."
  - https://developers.google.com/google-ads/api/reference/rpc/v26/MutateAdGroupsRequest
- Response: `{"results":[{"resourceName":"customers/{cid}/adGroups/{id}"}],"partialFailureError":{…}}`.
  - `adGroup` appears in each result only with `MUTABLE_RESOURCE`.
  - `partialFailureError` appears only when `partialFailure` is true and the errors are inside operations. Auth errors still come back as a top-level error.
  - Sources: https://developers.google.com/google-ads/api/reference/rpc/v26/MutateAdGroupsResponse and https://developers.google.com/google-ads/api/reference/rpc/v26/MutateAdGroupResult

### B4. Errors
- **REST wire shape:** `{"error":{"code":<HTTP code>,"message":"…","status":"INVALID_ARGUMENT","details":[{"@type":"type.googleapis.com/google.ads.googleads.v26.errors.GoogleAdsFailure","errors":[{"errorCode":{"requestError":"REQUIRED_FIELD_MISSING"},"message":"…","location":{"fieldPathElements":[{"fieldName":"operations","index":0},…]}}],"requestId":"…"}]}}`
  - `error.code` holds the **HTTP** status, not the gRPC number. https://google.aip.dev/193
  - The GoogleAdsFailure and errorCode content comes from https://developers.google.com/google-ads/api/docs/best-practices/understand-api-errors and https://developers.google.com/google-ads/api/docs/get-started/handle-errors. Those pages show the inner `google.rpc.Status` with gRPC code 3.
- **Status mapping:**

| HTTP | Status |
|---|---|
| 400 | INVALID_ARGUMENT |
| 401 | UNAUTHENTICATED |
| 403 | PERMISSION_DENIED |
| 429 | RESOURCE_EXHAUSTED |
| 500 | INTERNAL |
| 503 | UNAVAILABLE |
| 504 | DEADLINE_EXCEEDED |

  Source: understand-api-errors page above.
- **Bad OAuth token:** 401 with message "Request had invalid authentication credentials…", status UNAUTHENTICATED and details `@type google.rpc.DebugInfo`. That example has no GoogleAdsFailure. https://developers.google.com/google-ads/api/docs/best-practices/troubleshooting
- **Error codes to mock:**
  - **`authenticationError`:** OAUTH_TOKEN_INVALID, NOT_ADS_USER, CUSTOMER_NOT_FOUND. https://developers.google.com/google-ads/api/docs/get-started/common-errors
  - **`authorizationError`:** USER_PERMISSION_DENIED (missing or wrong `login-customer-id`), CUSTOMER_NOT_ENABLED, CLOUD_PROJECT_NOT_APPROVED_FOR_PRODUCTION. DEVELOPER_TOKEN_NOT_APPROVED is now deprecated. https://developers.google.com/google-ads/api/reference/rpc/v26/AuthorizationErrorEnum.AuthorizationError
  - **`quotaError`:** RESOURCE_EXHAUSTED ("Too many requests") and RESOURCE_TEMPORARILY_EXHAUSTED. https://developers.google.com/google-ads/api/reference/rpc/v26/QuotaErrorEnum.QuotaError
  - **`fieldMaskError`, `requestError` and others:** see the list of errors that `MutateAdGroups` can throw. https://developers.google.com/google-ads/api/reference/rpc/v26/AdGroupService/MutateAdGroups.md.txt
- **Test-only project calling a production account:** you get `AuthorizationError.CLOUD_PROJECT_NOT_APPROVED_FOR_PRODUCTION` in v25 and later, or `ACTION_NOT_PERMITTED` in v24 and earlier. (test-accounts page)
  - **[UNCONFIRMED]** The HTTP status is probably 403 PERMISSION_DENIED.

---

### Things to check on the first real call
1. Whether Meta's sandbox returns insights (the two Meta pages disagree).
2. Whether `POST /act_x/campaigns` returns `success` alongside `id`.
3. Meta's HTTP status for each error code.
4. Whether Meta accepts a JSON body and a Bearer header.
5. The HTTP status for `CLOUD_PROJECT_NOT_APPROVED_FOR_PRODUCTION`.

For a mock, record the real responses from the first sandbox and test-account calls and replay them.