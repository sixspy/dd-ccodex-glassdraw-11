(function (global) {
  const { defineComponent, ref, onMounted, h } = Vue;

  // glassdraw-11 口径（写法甲）：合格章未盖前，应力栏保持空白。
  // 表格应力列只渲染 /shipping/lots 投影出的正式 stress_mpa
  // （服务端仅在 stamp_applied=1 时关联 stress_stamps），
  // 绝不再用可被章前预填置位的 stress_checked 充当测定结论。
  const EVENT_LABELS = {
    stress_prefill_rejected: "章前预填被拒",
    stress_prefill_quarantined: "残留预填清出正式栏",
    quick_test_recorded: "测厚快测时间登记",
    stress_stamped: "盖合格章·应力同笔升正",
  };

  function fmtTime(t) {
    return t ? String(t).replace("T", " ").replace("Z", "") : "—";
  }

  function fmtMpa(v) {
    return v != null && v !== "" ? Number(v).toFixed(1) + " MPa" : "—";
  }

  const ShippingView = defineComponent({
    name: "ShippingView",
    setup() {
      const lots = ref([]);
      const chronicle = ref([]);
      const stressText = ref("");
      const outCount = ref(48);
      const selectedId = ref(1);
      const err = ref("");
      const ok = ref("");

      async function load() {
        const res = await GlassApi.shipping.lots();
        lots.value = res.items || [];
      }

      async function loadChronicle() {
        try {
          const res = await GlassApi.audit.chronicle();
          chronicle.value = (res.items || []).slice(-12).reverse();
        } catch (_e) {
          chronicle.value = [];
        }
      }

      function readStress() {
        const v = Number(stressText.value);
        if (stressText.value === "" || !Number.isFinite(v) || v <= 0 || v > 200) {
          err.value = "请输入 0～200 之间的应力 MPa；章未盖时预填会被服务端拒绝。";
          return null;
        }
        return v;
      }

      async function doStress() {
        err.value = "";
        ok.value = "";
        const v = readStress();
        if (v === null) return;
        try {
          await GlassApi.shipping.stress(selectedId.value, v);
          ok.value = "应力登记已受理";
        } catch (e) {
          err.value = e.message;
        } finally {
          await load();
          await loadChronicle();
        }
      }

      async function doStamp() {
        err.value = "";
        ok.value = "";
        const v = readStress();
        if (v === null) return;
        try {
          await GlassApi.shipping.stamp(selectedId.value, v);
          ok.value = "出窑合格章已盖：应力 " + v + " MPa 已与章同笔写入正式栏";
          stressText.value = "";
          await load();
          await loadChronicle();
        } catch (e) {
          err.value = e.message;
          await loadChronicle();
        }
      }

      async function alignOut() {
        err.value = "";
        ok.value = "";
        try {
          await GlassApi.shipping.outCount(selectedId.value, outCount.value);
          ok.value = "出窑支数已对齐";
          await load();
        } catch (e) {
          err.value = e.message;
        }
      }

      onMounted(function () {
        load();
        loadChronicle();
      });

      return function render() {
        return h("div", {}, [
          h("h2", { class: "page-title" }, "出窑合格"),
          err.value ? h("div", { class: "alert error" }, err.value) : null,
          ok.value ? h("div", { class: "alert ok" }, ok.value) : null,
          h("div", { class: "card" }, [
            h("h3", {}, "合格章与应力联检"),
            h("label", {}, "批次 ID"),
            h("input", {
              type: "number",
              value: selectedId.value,
              onInput: function (e) {
                selectedId.value = Number(e.target.value);
              },
            }),
            h("label", {}, "应力 MPa（正式栏仅在盖合格章时写入）"),
            h("input", {
              type: "number",
              step: "0.1",
              min: "0",
              max: "200",
              placeholder: "章未盖前留空，禁止预填",
              value: stressText.value,
              onInput: function (e) {
                stressText.value = e.target.value;
              },
            }),
            h("label", {}, "出窑支数"),
            h("input", {
              type: "number",
              value: outCount.value,
              onInput: function (e) {
                outCount.value = Number(e.target.value);
              },
            }),
            h("div", { class: "toolbar" }, [
              h("button", { class: "secondary", onClick: doStress }, "登记应力（章前预填将被拒）"),
              h("button", { onClick: alignOut }, "对齐支数"),
              h("button", { onClick: doStamp }, "盖合格章"),
            ]),
            h(
              "p",
              { style: "font-size:0.85rem;color:#5a7a99;margin:0.5rem 0 0" },
              "口径 glassdraw-11：合格章未盖前应力栏保持空白；十二兆帕若从上一批抄来，也不能先落进本批。"
            ),
          ]),
          h("div", { class: "card" }, [
            h(
              "table",
              { class: "data" },
              h("thead", {}, [
                h("tr", {}, [
                  h("th", {}, "批次"),
                  h("th", {}, "入窑"),
                  h("th", {}, "出窑"),
                  h("th", {}, "应力栏 MPa"),
                  h("th", {}, "快测时间"),
                  h("th", {}, "合格章"),
                  h("th", {}, "状态"),
                ]),
              ]),
              h(
                "tbody",
                {},
                lots.value.map(function (l) {
                  return h("tr", { key: l.id }, [
                    h("td", {}, l.lot_code),
                    h("td", {}, l.in_tube_count),
                    h("td", {}, l.out_tube_count != null ? l.out_tube_count : "—"),
                    // 应力栏：只显示盖章同笔落库的正式 stress_mpa，章未盖一律空白占位
                    h(
                      "td",
                      { class: l.stress_mpa != null ? "stress-official" : "stress-blank" },
                      fmtMpa(l.stress_mpa)
                    ),
                    h("td", {}, fmtTime(l.quick_test_at)),
                    h("td", {}, l.stamp_applied ? "已盖" : "未盖"),
                    h("td", {}, l.ship_status),
                  ]);
                })
              )
            ),
          ]),
          h("div", { class: "card" }, [
            h("h3", {}, "预填留痕 · 编年审计"),
            chronicle.value.length === 0
              ? h("p", { style: "color:#7a8aa0" }, "暂无留痕")
              : h(
                  "table",
                  { class: "data" },
                  h("thead", {}, [
                    h("tr", {}, [
                      h("th", {}, "时间"),
                      h("th", {}, "事件"),
                      h("th", {}, "批次"),
                      h("th", {}, "应力 MPa"),
                      h("th", {}, "填写人"),
                    ]),
                  ]),
                  h(
                    "tbody",
                    {},
                    chronicle.value.map(function (e) {
                      return h("tr", { key: e.id }, [
                        h("td", {}, fmtTime(e.created_at)),
                        h("td", {}, EVENT_LABELS[e.event_type] || e.event_type),
                        h("td", {}, e.lot_code || e.lot_id || "—"),
                        h("td", {}, e.stress_mpa != null ? Number(e.stress_mpa).toFixed(1) : "—"),
                        h("td", {}, e.filler_name || e.filler_id || "—"),
                      ]);
                    })
                  )
                )
          ]),
        ]);
      };
    },
  });

  global.GlassShippingView = ShippingView;
})(window);
