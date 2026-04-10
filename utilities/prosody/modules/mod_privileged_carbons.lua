local st = require "util.stanza";
local jid_bare = require "util.jid".bare;

local xmlns_privilege = "urn:xmpp:privilege:2";
local xmlns_forward = "urn:xmpp:forward:0";
local xmlns_carbons = "urn:xmpp:carbons:2";
local bare_sessions = prosody.bare_sessions;

local allowed_component_jid = module:get_option_string("privileged_entity_jid");

module:log("info", "mod_privileged_carbons loaded for host=%s privileged_entity_jid=%s", module.host or "?", allowed_component_jid or "");

local function iter_sessions(user_sessions)
	if not user_sessions or not user_sessions.sessions then
		return function() return nil end;
	end
	return pairs(user_sessions.sessions);
end

local function unwrap_forwarded_message(stanza)
	local privilege = stanza:get_child("privilege", xmlns_privilege);
	if not privilege then
		return nil;
	end
	local forwarded = privilege:get_child("forwarded", xmlns_forward);
	if not forwarded then
		return nil;
	end
	for _, tag in ipairs(forwarded.tags or {}) do
		if tag.name == "message" then
			return tag;
		end
	end
	return nil;
end

local xmlns_reply = "urn:xmpp:reply:0";
local xmlns_oob = "jabber:x:oob";
local xmlns_attachments = "urn:xmpp:attachments";
local xmlns_sid = "urn:xmpp:sid:0";

local function first_stanza_id(inner)
	for tag in inner:childtags("stanza-id", xmlns_sid) do
		local stanza_id = (tag.attr and tag.attr.id) or "";
		if stanza_id ~= "" then
			return stanza_id;
		end
	end
	return "";
end

local function clone_inner_message(inner, override_from, override_to)
	local msg_type = (inner.attr and inner.attr.type) or "chat";
	local inner_from = override_from or (inner.attr and inner.attr.from) or "";
	local inner_to = override_to or (inner.attr and inner.attr.to) or "";
	local inner_id = (inner.attr and inner.attr.id) or "";
	local body_text = "";
	local body_el = inner:get_child("body");
	if body_el then body_text = body_el:get_text() or ""; end
	local inner_msg = st.stanza("message", { from = inner_from, to = inner_to, id = inner_id, type = msg_type, xmlns = "jabber:client" })
		:tag("body"):text(body_text):up();
	local reply_el = inner:get_child("reply", xmlns_reply);
	if reply_el then
		local reply_id = (reply_el.attr and reply_el.attr.id) or "";
		local reply_to = (reply_el.attr and reply_el.attr.to) or "";
		inner_msg:tag("reply", { xmlns = xmlns_reply, id = reply_id, to = reply_to }):up();
	end
	-- Preserve OOB attachment URL so image/file messages appear correctly.
	local oob_el = inner:get_child("x", xmlns_oob);
	if oob_el then
		inner_msg:add_child(st.clone(oob_el));
	end
	local att_el = inner:get_child("attachment", xmlns_attachments);
	if att_el then
		inner_msg:add_child(st.clone(att_el));
	end
	return inner_msg, msg_type;
end

local function build_sent_carbon(inner, user_bare)
	local inner_msg, msg_type = clone_inner_message(inner, user_bare, nil);
	return st.message({ from = user_bare, type = msg_type, xmlns = "jabber:client" })
		:tag("sent", { xmlns = xmlns_carbons })
			:tag("forwarded", { xmlns = xmlns_forward })
				:add_child(inner_msg)
			:up()
		:up();
end

local function build_received_carbon(inner, user_bare)
	local inner_msg, msg_type = clone_inner_message(inner, nil, user_bare);
	return st.message({ from = user_bare, type = msg_type, xmlns = "jabber:client" })
		:tag("received", { xmlns = xmlns_carbons })
			:tag("forwarded", { xmlns = xmlns_forward })
				:add_child(inner_msg)
			:up()
		:up();
end

local function deliver_carbon_to_user_sessions(bare_jid, carbon_builder, inner)
	local user_sessions = bare_sessions[bare_jid];
	local inner_id = (inner.attr and inner.attr.id) or "";
	local stanza_id = first_stanza_id(inner);
	local bare_from = jid_bare((inner.attr and inner.attr.from) or "");
	local bare_to = jid_bare((inner.attr and inner.attr.to) or "");
	if not user_sessions then
		module:log(
			"info",
			"Privileged carbon skipped for offline user=%s from=%s to=%s message_id=%s stanza_id=%s",
			bare_jid or "?",
			bare_from or "?",
			bare_to or "?",
			inner_id ~= "" and inner_id or "-",
			stanza_id ~= "" and stanza_id or "-"
		);
		return true;
	end
	local carbon = carbon_builder(inner, bare_jid);
	local delivered = false;
	for _, session in iter_sessions(user_sessions) do
		if session.full_jid and session.send then
			local copy = st.clone(carbon);
			copy.attr.xmlns = "jabber:client";
			copy.attr.to = session.full_jid;
			session.send(copy);
			delivered = true;
		end
	end
	module:log(
		"debug",
		"Privileged carbon delivered user=%s delivered=%s from=%s to=%s message_id=%s stanza_id=%s",
		bare_jid,
		tostring(delivered),
		bare_from or "?",
		bare_to or "?",
		inner_id ~= "" and inner_id or "-",
		stanza_id ~= "" and stanza_id or "-"
	);
	return true;
end

local function handle_privileged_carbon(event)
	local origin, stanza = event.origin, event.stanza;
	if not origin or origin.type ~= "component" then
		return nil;
	end
	if allowed_component_jid and allowed_component_jid ~= "" and origin.host ~= allowed_component_jid then
		module:log("debug", "Ignoring privileged message from unexpected component %s", origin.host or "?");
		return nil;
	end

	local inner = unwrap_forwarded_message(stanza);
	if not inner then
		module:log("debug", "Ignoring privileged message without forwarded payload from %s", origin.host or "?");
		return nil;
	end

	local bare_from = jid_bare((inner.attr and inner.attr.from) or "");
	local bare_to = jid_bare((inner.attr and inner.attr.to) or "");

	-- Outgoing (sent) carbon: inner message is FROM a local user TO a contact.
	if bare_from and bare_from ~= "" and bare_from:match("@(.+)$") == module.host then
		return deliver_carbon_to_user_sessions(bare_from, build_sent_carbon, inner);
	end

	-- Incoming (received) carbon: inner message is FROM an external contact TO a local user.
	if bare_to and bare_to ~= "" and bare_to:match("@(.+)$") == module.host then
		return deliver_carbon_to_user_sessions(bare_to, build_received_carbon, inner);
	end

	module:log("debug", "Ignoring privileged carbon: neither from nor to is local (from=%s to=%s)", bare_from or "?", bare_to or "?");
	return nil;
end

module:hook("message/host", handle_privileged_carbon, 10);
