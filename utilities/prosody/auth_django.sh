#!/bin/sh
set -eu

AUTH_ENDPOINT="${PROSODY_AUTH_ENDPOINT:-http://localhost/internal/prosody/auth/}"
AUTH_SOCKET_PATH="${PROSODY_AUTH_SOCKET_PATH:-/var/run/asgi-gather.sock}"
PROSODY_SECRET="${XMPP_SECRET:-}"

b64url() {
  printf '%s' "$1" | base64 | tr -d '\n=' | tr '+/' '-_'
}

http_get() {
  url="$1"
  if [ -n "$AUTH_SOCKET_PATH" ] && [ -S "$AUTH_SOCKET_PATH" ] && command -v lua >/dev/null 2>&1; then
    AUTH_SOCKET_PATH="$AUTH_SOCKET_PATH" lua - "$url" <<'LUA'
local socket_unix = require("socket.unix")

local url = arg[1]
local socket_path = os.getenv("AUTH_SOCKET_PATH") or ""
if socket_path == "" then
  os.exit(1)
end

local path = url:match("^https?://[^/]+(.*)$") or "/"
if path == "" then
  path = "/"
end

local client, err = socket_unix()
if not client then
  os.exit(1)
end
client:settimeout(5)
local ok, connect_err = client:connect(socket_path)
if not ok then
  os.exit(1)
end

local req = "GET " .. path .. " HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n"
local sent, send_err = client:send(req)
if not sent then
  client:close()
  os.exit(1)
end

local chunks = {}
while true do
  local chunk, recv_err, partial = client:receive(4096)
  if chunk and chunk ~= "" then
    chunks[#chunks + 1] = chunk
  elseif partial and partial ~= "" then
    chunks[#chunks + 1] = partial
  end
  if recv_err == "closed" then
    break
  end
  if recv_err then
    client:close()
    os.exit(1)
  end
end
client:close()

local response = table.concat(chunks)
local header_blob, body = response:match("^(.-)\r\n\r\n(.*)$")
if not header_blob then
  os.exit(1)
end
local status_line = header_blob:match("([^\r\n]+)") or ""
local code = tonumber(status_line:match("%s(%d%d%d)%s")) or 0
if code >= 200 and code < 300 then
  io.write(body or "")
end
LUA
    return
  fi
  if command -v wget >/dev/null 2>&1; then
    wget -qO- -T 5 "$url" 2>/dev/null
    return
  fi
  if command -v curl >/dev/null 2>&1; then
    curl -fsS --max-time 5 "$url" 2>/dev/null
    return
  fi
  if command -v lua >/dev/null 2>&1; then
    lua - "$url" <<'LUA'
local http = require("socket.http")
local ltn12 = require("ltn12")
http.TIMEOUT = 5
local chunks = {}
local _, code = http.request({
  url = arg[1],
  sink = ltn12.sink.table(chunks),
})
if tonumber(code) and tonumber(code) >= 200 and tonumber(code) < 300 then
  io.write(table.concat(chunks))
end
LUA
    return
  fi
  return 1
}

while IFS= read -r line; do
  if [ -z "$line" ] || [ -z "$PROSODY_SECRET" ]; then
    printf '0\n'
    continue
  fi
  secret_b64="$(b64url "$PROSODY_SECRET")"
  line_b64="$(b64url "$line")"
  result="$(http_get "$AUTH_ENDPOINT?secret_b64=$secret_b64&line_b64=$line_b64" || printf '0')"
  case "$result" in
    1|1$'\n')
      printf '1\n'
      ;;
    *)
      printf '0\n'
      ;;
  esac
done
