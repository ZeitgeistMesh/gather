-- mod_mam_stanzaid_lookup.lua
--
-- Prosody module that lets the privileged GIA component resolve a Prosody
-- MAM stanza-id given a plain XMPP message `id` attribute value.
--
-- The component sends an IQ get to the server host:
--
--   <iq type="get" to="domain" from="component@domain" id="...">
--     <query xmlns="urn:xf:gia:mam-lookup:0">
--       <user>operator@domain</user>
--       <message-id>original-xmpp-message-id</message-id>
--       <with>contact-jid@component.domain</with>   (optional, narrows search)
--       <ts>1710000000000</ts>                      (ms epoch, optional, narrows search)
--     </query>
--   </iq>
--
-- If found, Prosody replies:
--
--   <iq type="result" ...>
--     <query xmlns="urn:xf:gia:mam-lookup:0">
--       <stanza-id>prosody-archive-id</stanza-id>
--     </query>
--   </iq>
--
-- If not found:
--
--   <iq type="result" ...>
--     <query xmlns="urn:xf:gia:mam-lookup:0"/>
--   </iq>

local st = require "util.stanza";
local jid_bare = require "util.jid".bare;
local jid_node = require "util.jid".node;

local xmlns_lookup = "urn:xf:gia:mam-lookup:0";

-- Time window around the provided ts to search (seconds each side)
local WINDOW_SECONDS = 30;

-- Maximum messages to scan in the archive window
local MAX_SCAN = 100;

local allowed_component_jid = module:get_option_string("privileged_entity_jid");

module:log("info", "mod_mam_stanzaid_lookup loaded host=%s allowed_component=%s",
    module.host or "?", allowed_component_jid or "(any)");

local function is_allowed_requester(from_jid)
    if not allowed_component_jid or allowed_component_jid == "" then
        return true;
    end
    local from_bare = jid_bare(from_jid or "");
    return from_bare == allowed_component_jid or from_jid == allowed_component_jid;
end

local function child_text(stanza, name)
    -- Child elements share xmlns_lookup; fall back to namespace-less match for
    -- clients that inherit namespace from the parent.
    local el = stanza:get_child(name, xmlns_lookup) or stanza:get_child(name, "");
    if not el then return nil; end
    return el:get_text();
end

local function handle_lookup_iq(event)
    local origin, stanza = event.origin, event.stanza;
    if not stanza or stanza.attr.type ~= "get" then return nil; end

    local query_el = stanza:get_child("query", xmlns_lookup);
    if not query_el then return nil; end

    local from_jid = stanza.attr.from or (origin and origin.full_jid) or "";
    if not is_allowed_requester(from_jid) then
        module:log("warn", "mam-lookup rejected: requester %s not allowed", from_jid);
        origin.send(st.error_reply(stanza, "auth", "forbidden", "Component not authorised for MAM lookup"));
        return true;
    end

    local user_jid = child_text(query_el, "user") or "";
    local message_id = child_text(query_el, "message-id") or "";
    local with_jid = child_text(query_el, "with") or "";
    local ts_str = child_text(query_el, "ts") or "0";

    if user_jid == "" or message_id == "" then
        module:log("debug", "mam-lookup: missing user or message-id");
        origin.send(st.error_reply(stanza, "modify", "bad-request", "user and message-id are required"));
        return true;
    end

    local user_bare = jid_bare(user_jid);
    local username = jid_node(user_bare);
    if not username or username == "" then
        module:log("debug", "mam-lookup: invalid user jid %s", user_jid);
        origin.send(st.error_reply(stanza, "modify", "bad-request", "Invalid user JID"));
        return true;
    end

    -- Build archive query filter
    local ts_ms = tonumber(ts_str) or 0;
    local ts_sec = ts_ms > 0 and (ts_ms / 1000) or nil;

    local query_filter = {};
    if with_jid ~= "" then
        query_filter.with = with_jid;
    end
    if ts_sec then
        -- Search a window of ±WINDOW_SECONDS around the given timestamp
        query_filter.start = ts_sec - WINDOW_SECONDS;
        query_filter["end"] = ts_sec + WINDOW_SECONDS;
    end
    query_filter.limit = MAX_SCAN;
    -- Most-recent-first order is not standard in all versions; default is oldest-first.

    module:log("debug", "mam-lookup: searching archive user=%s message_id=%s with=%s ts_sec=%s",
        user_bare, message_id, with_jid or "(any)", tostring(ts_sec));

    -- Open the user's MAM archive
    local archive = module:open_store("archive", "archive");
    if not archive then
        module:log("warn", "mam-lookup: could not open archive store");
        local reply = st.reply(stanza);
        reply:tag("query", { xmlns = xmlns_lookup }):up();
        origin.send(reply);
        return true;
    end

    local found_stanza_id = nil;
    local ok, err_msg;

    ok, err_msg = pcall(function()
        local results_iter, total = archive:find(username, query_filter);
        if not results_iter then
            module:log("debug", "mam-lookup: archive:find returned nil for user=%s err=%s", username, tostring(total));
            return;
        end
        local count = 0;
        for stanza_id, item, when, with in results_iter do
            count = count + 1;
            -- item is the archived stanza (a util.stanza object)
            local item_id = item and item.attr and item.attr.id;
            if item_id and item_id == message_id then
                found_stanza_id = stanza_id;
                module:log("debug", "mam-lookup: found stanza_id=%s for message_id=%s", stanza_id, message_id);
                break;
            end
            if count >= MAX_SCAN then
                module:log("debug", "mam-lookup: scan limit reached for user=%s", username);
                break;
            end
        end
    end);

    if not ok then
        module:log("warn", "mam-lookup: archive scan error for user=%s: %s", username, tostring(err_msg));
    end

    local reply = st.reply(stanza);
    local reply_query = reply:tag("query", { xmlns = xmlns_lookup });
    if found_stanza_id then
        reply_query:tag("stanza-id"):text(tostring(found_stanza_id)):up();
    end
    reply_query:up();
    origin.send(reply);
    return true;
end

-- Hook on iq-get stanzas addressed to the host (server domain)
module:hook("iq-get/host/" .. xmlns_lookup .. ":query", handle_lookup_iq, 10);
