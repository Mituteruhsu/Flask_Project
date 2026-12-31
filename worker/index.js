import { DurableObject } from "cloudflare:workers";

const PORT = 8000;
const IDLE_MS = 10 * 60 * 1000; // 閒置 10 分鐘後休眠，停止計費
const START_TIMEOUT_MS = 60 * 1000;

export class FlaskContainer extends DurableObject {
  async fetch(request) {
    try {
      await this.ensureReady();
    } catch (err) {
      console.error("container start failed:", err);
      return new Response("服務啟動中，請稍後再試", {
        status: 503,
        headers: { "Retry-After": "10", "Content-Type": "text/plain; charset=utf-8" },
      });
    }
    return this.ctx.container.getTcpPort(PORT).fetch(toContainer(request));
  }

  // 同時進來的請求共用同一次啟動
  ensureReady() {
    if (this.ctx.container.running && this.ready) return this.ready;
    this.ready = this.start().catch((err) => {
      this.ready = undefined;
      throw err;
    });
    return this.ready;
  }

  async start() {
    const container = this.ctx.container;
    if (!container.running) {
      container.start({
        image: container.images.base,
        instance: "standard-1", // OCR 執行時約需 750 MB 記憶體
        enableInternet: true, // 需要連線外部 PostgreSQL
        env: {
          APP_ENV: "production",
          DATABASE_URL: this.env.DATABASE_URL,
          SECRET_KEY: this.env.SECRET_KEY,
          ADMIN_PASSWORD: this.env.ADMIN_PASSWORD,
        },
      });
      container.monitor().catch((err) => console.error("container exited:", err));
    }
    await container.setInactivityTimeout(IDLE_MS);

    const deadline = Date.now() + START_TIMEOUT_MS;
    while (Date.now() < deadline) {
      if (!container.running) throw new Error("container stopped during startup");
      try {
        const res = await container.getTcpPort(PORT).fetch("http://container/demo/");
        await res.body?.cancel();
        if (res.ok) return;
      } catch {
        // 尚未開始監聽
      }
      await new Promise((resolve) => setTimeout(resolve, 500));
    }
    throw new Error("container did not become ready in time");
  }
}

// 容器內走 HTTP；TLS 由 Cloudflare 終結
function toContainer(request) {
  const url = new URL(request.url);
  url.protocol = "http:";
  return new Request(url, request);
}

export default {
  fetch(request, env) {
    return env.FLASK_CONTAINER.getByName("main").fetch(request);
  },
};
