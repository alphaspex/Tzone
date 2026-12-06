// Authenticated Cloudflare D1 Worker Gateway for Tzone (tzone-d1-gateway)
// Bound to D1 database `tzone-db` (60c0bc69-d31c-43c6-9b36-4b2616a21281) as `env.DB`.
// Requires Worker secret `GATEWAY_TOKEN` (set via `npx wrangler secret put GATEWAY_TOKEN --name tzone-d1-gateway`).

const encoder = new TextEncoder();

function timingSafeEqualStr(a, b) {
  if (typeof a !== "string" || typeof b !== "string") return false;
  const aBytes = encoder.encode(a);
  const bBytes = encoder.encode(b);
  if (aBytes.byteLength !== bBytes.byteLength) return false;
  let diff = 0;
  for (let i = 0; i < aBytes.byteLength; i += 1) {
    diff |= aBytes[i] ^ bBytes[i];
  }
  return diff === 0;
}

function jsonResponse(status, payload) {
  return new Response(JSON.stringify(payload), {
    status,
    headers: {
      "Content-Type": "application/json; charset=utf-8",
      "Cache-Control": "no-store",
    },
  });
}

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    const reqId = request.headers.get("cf-ray") || crypto.randomUUID();

    if (request.method === "GET" && url.pathname === "/health") {
      try {
        const probe = await env.DB.prepare("SELECT 1 AS ok").first();
        return jsonResponse(200, {
          ok: true,
          service: "tzone-d1-gateway",
          database_connected: probe?.ok === 1,
          token_configured: Boolean(env.GATEWAY_TOKEN),
        });
      } catch {
        return jsonResponse(503, {
          ok: false,
          service: "tzone-d1-gateway",
          database_connected: false,
        });
      }
    }

    if (!env.GATEWAY_TOKEN || typeof env.GATEWAY_TOKEN !== "string" || env.GATEWAY_TOKEN.length < 16) {
      console.error(JSON.stringify({ level: "error", event: "gateway_unconfigured", reqId }));
      return jsonResponse(503, {
        success: false,
        errors: [{ code: 503, message: "GATEWAY_TOKEN secret is not configured on this Worker." }],
      });
    }

    const auth = request.headers.get("Authorization") || "";
    const expected = "Bearer " + env.GATEWAY_TOKEN;
    if (!timingSafeEqualStr(auth, expected)) {
      console.warn(JSON.stringify({ level: "warn", event: "unauthorized_request", reqId, path: url.pathname }));
      return jsonResponse(401, {
        success: false,
        errors: [{ code: 401, message: "Unauthorized" }],
      });
    }

    if (request.method !== "POST" || (url.pathname !== "/query" && url.pathname !== "/api/d1/query")) {
      return jsonResponse(404, {
        success: false,
        errors: [{ code: 404, message: "Not found" }],
      });
    }

    let body;
    try {
      body = await request.json();
    } catch {
      return jsonResponse(400, {
        success: false,
        errors: [{ code: 400, message: "Invalid JSON body" }],
      });
    }

    try {
      const start = Date.now();
      if (Array.isArray(body.batch)) {
        const stmts = body.batch.map((item) => {
          const stmt = env.DB.prepare(String(item.sql || ""));
          const params = Array.isArray(item.params) ? item.params : [];
          return params.length ? stmt.bind(...params) : stmt;
        });
        const batchRes = await env.DB.batch(stmts);
        console.log(
          JSON.stringify({
            level: "info",
            event: "d1_batch",
            reqId,
            count: stmts.length,
            durationMs: Date.now() - start,
          })
        );
        return jsonResponse(200, { success: true, errors: [], messages: [], result: batchRes });
      }

      const sql = String(body.sql || "").trim();
      if (!sql) {
        return jsonResponse(400, {
          success: false,
          errors: [{ code: 400, message: "Missing sql string" }],
        });
      }
      const params = Array.isArray(body.params) ? itemParams(body.params) : [];
      const stmt = params.length ? env.DB.prepare(sql).bind(...params) : env.DB.prepare(sql);
      const res = await stmt.all();
      console.log(
        JSON.stringify({
          level: "info",
          event: "d1_query",
          reqId,
          durationMs: Date.now() - start,
          rowsRead: res.meta?.rows_read ?? 0,
          rowsWritten: res.meta?.rows_written ?? 0,
        })
      );
      return jsonResponse(200, {
        success: true,
        errors: [],
        messages: [],
        result: [{ results: res.results || [], success: Boolean(res.success), meta: res.meta || {} }],
      });
    } catch (err) {
      const msg = err instanceof Error ? err.message : String(err);
      console.error(JSON.stringify({ level: "error", event: "d1_error", reqId, message: msg }));
      return jsonResponse(500, {
        success: false,
        errors: [{ code: 500, message: msg }],
      });
    }
  },
};

function itemParams(arr) {
  return arr.map((v) => (typeof v === "boolean" ? (v ? 1 : 0) : v));
}
