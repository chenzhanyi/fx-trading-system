/* 先核對來源，再建立獨立任務。若未收到提交結果，保留可核對的新代號。 */
(function () {
  "use strict";
  const FX = window.FX, h = FX.h;
  FX.regenerationButton = function (box, d) {
    const path = "/api/gen/" + encodeURIComponent(d.code) + "/regenerate";
    const open = h("button.btn", { type: "button", "aria-expanded": "false", onclick: toggle }, "重新生成");
    const panel = h("section.panel.strategy-regenerate", { "aria-label": "重新生成策略" });
    let busy = false;
    function toggle() {
      if (busy) return;
      if (panel.isConnected) {
        panel.remove();
        open.setAttribute("aria-expanded", "false");
        open.focus({ preventScroll: true });
        return;
      }
      box.prepend(panel);
      open.setAttribute("aria-expanded", "true");
      FX.load(panel, path, render);
    }
    function render(view) {
      if (!panel.isConnected) return;
      const problem = FX.generationProblem(view);
      if (problem || view.code !== d.code || !view.new_code || !view.revision) {
        panel.appendChild(FX.errorBox(problem || "無法核對重新生成的來源。", () => FX.load(panel, path, render)));
        return;
      }
      if (view.blocked_reason) {
        panel.append(h("h3", null, "目前不能重新生成"), h("p.warn", { role: "status" }, view.blocked_reason),
          h("div.toolbar", null, h("button.btn", { type: "button", onclick: () => FX.load(panel, path, render) }, "重新核對"),
            h("button.btn", { type: "button", onclick: toggle }, "關閉")));
        return;
      }
      const models = [...new Set(Object.values(view.models || {}).filter(Boolean))];
      const modelText = models.length === 1 ? models[0] : ["sheet", "impl", "review"]
        .map((k) => FX.genTool.ROLE_LABEL[k] + " " + (view.models?.[k] || "按目前設定")).join(" · ");
      const symbols = view.symbols || [];
      const choose = !view.symbol ? h("select", { required: true, "aria-label": "生成品種" },
        h("option", { value: "" }, "選擇品種"), symbols.map((s) => h("option", { value: s }, s))) : null;
      const text = view.needs_text ? h("textarea", { required: true, rows: 5, "aria-label": "策略思路",
        placeholder: "未保存原稿，請補充策略思路。" }) : null;
      const submit = h("button.btn.primary", { type: "submit" }, "確認並加入生成隊列");
      const cancel = h("button.btn", { type: "button", onclick: toggle }, "取消");
      const note = h("div", { role: "status" });
      const genLink = h("a.btn", { href: "#/gen/" + encodeURIComponent(view.new_code) }, "查看新任務");
      const blocked = view.symbol && !symbols.includes(view.symbol);
      if (blocked) submit.disabled = true;
      const form = h("form", null,
        h("h3", null, "另建策略，從頭生成"),
        h("p", null, [view.source, view.symbol, modelText].filter(Boolean).join(" · ")),
        h("p.muted", null, "新代號 ", h("code", null, view.new_code), "。保留原策略與回測，重新校驗和篩選後再評估。"),
        h("p.muted", null, "本次會使用生成額度。未決問題由你裁定，新策略需手動凍結。"),
        view.paused ? h("p.warn", null, "隊列暫停中，加入後須等恢復才會開始。") : null,
        blocked ? h("p.warn", null, "此品種尚未接入策略生成，請先核對品種設定。") : null,
        text, h("div.toolbar", null, choose, submit, cancel), note);
      form.addEventListener("submit", async (event) => {
        event.preventDefault();
        if (!form.isConnected || busy || submit.disabled || !form.reportValidity()) return;
        const body = { revision: view.revision };
        if (choose) body.symbol = choose.value;
        if (text) body.text = text.value;
        busy = open.disabled = submit.disabled = cancel.disabled = true;
        note.textContent = "正在核對來源並建立任務…";
        try {
          const result = await FX.postGeneration(view, path, body);
          if (result.code !== view.new_code) throw new Error("未能確認新代號");
          const message = result.queued ? (result.paused ? "已加入隊列，等待恢復。" : "新策略已排入生成隊列。")
            : "已建立新策略，未能排隊。" + (result.error || "");
          FX.fill(panel, h("div.toolbar", { role: "status" }, h("span." + (result.queued ? "ok" : "warn"), null, message),
            h("code", null, result.code), genLink));
        } catch (err) {
          FX.fill(note, FX.errorBox(err.message),
            err.status && err.status < 500 ? "請關閉後重新核對。" :
              ["提交結果待確認，請先查閱新代號，避免重複提交。", genLink]);
        } finally {
          busy = open.disabled = cancel.disabled = false;
        }
      });
      panel.appendChild(form);
      (text || choose || cancel).focus({ preventScroll: true });
    }
    return open;
  };
})();
