import { useEffect, useRef } from "react";
import { useNavigate } from "react-router-dom";
import { STYLE, MARKUP, init } from "./landingStory";
import { track } from "../analytics";

// Scenes in scroll order; reaching each one is reported once per visit to see where people stop.
const SCENES: Record<string, string> = { cover: "cover", what: "what", pull: "pull", open: "open", orb: "orb", pin: "pin", endEl: "end" };

// The intro is one long scroll story (a mark that travels between scenes, tone shifts, pinned
// scenes). It lives in a shadow root so its many generic class names cannot clash with the app's CSS.
export default function Landing() {
  const hostRef = useRef<HTMLDivElement>(null);
  const navigate = useNavigate();

  useEffect(() => {
    const host = hostRef.current!;
    const root = host.shadowRoot || host.attachShadow({ mode: "open" });
    root.innerHTML = `<style>${STYLE}</style><div class="root">${MARKUP}</div>`;
    const stop = init(root, host, navigate);

    const seen = new Set<string>();
    const observer = new IntersectionObserver((entries) => {
      for (const entry of entries) {
        const scene = SCENES[entry.target.id];
        if (!entry.isIntersecting || seen.has(scene)) continue;
        seen.add(scene);
        track("landing_scene_view", { scene, scene_index: Object.values(SCENES).indexOf(scene) + 1 });
      }
    }, { threshold: 0.3 });
    Object.keys(SCENES).forEach((id) => {
      const el = root.getElementById(id);
      if (el) observer.observe(el);
    });

    // Which button started the app: the one in the top bar or the one at the end of the story.
    const onClick = (e: Event) => {
      const el = (e.target as Element).closest?.("[data-go]");
      if (!el) return;
      const target = el.getAttribute("data-go");
      track("cta_click", { target, position: el.closest(".bar") ? "top_bar" : "end", scenes_seen: seen.size });
    };
    root.addEventListener("click", onClick, true);

    return () => {
      observer.disconnect();
      root.removeEventListener("click", onClick, true);
      stop();
      root.innerHTML = "";
    };
  }, [navigate]);

  return <div ref={hostRef} />;
}
