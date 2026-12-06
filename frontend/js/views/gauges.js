(function (global) {
  const { defineComponent, ref, onMounted, h } = Vue;

  // glassdraw-11：测厚联检承担应力快测时间登记。快测时间为空 = 还没测，
  // 出窑合格页的应力栏就不该有数；正式应力数值只在盖合格章时同笔落库。
  function fmtTime(t) {
    return t ? String(t).replace("T", " ").replace("Z", "") : "—";
  }

  const GaugesView = defineComponent({
    name: "GaugesView",
    setup() {
      const rows = ref([]);
      const summary = ref({});
      const quickRows = ref([]);
      const quickLotId = ref(1);
      const quickMsg = ref("");
      const form = ref({
        sample_tube_no: "",
        kiln_slot_code: "K-A01",
        measured_mm: 1.4,
        gauge_reading_ok: true,
      });
      const err = ref("");

      async function load() {
        try {
          const a = await GlassApi.gauges.list();
          rows.value = a.items || [];
          summary.value = await GlassApi.gauges.summary();
          const q = await GlassApi.gauges.quickTests();
          quickRows.value = q.items || [];
        } catch (e) {
          err.value = e.message;
        }
      }

      async function submit() {
        err.value = "";
        try {
          await GlassApi.gauges.create(form.value);
          form.value.sample_tube_no = "";
          await load();
        } catch (e) {
          err.value = e.message;
        }
      }

      async function markReturn(id) {
        await GlassApi.gauges.markReturn(id);
        await load();
      }

      async function registerQuickTest() {
        err.value = "";
        quickMsg.value = "";
        try {
          const r = await GlassApi.gauges.recordQuickTest(Number(quickLotId.value));
          quickMsg.value = "应力快测时间已登记：" + fmtTime(r.quick_test_at);
          await load();
        } catch (e) {
          err.value = e.message;
        }
      }

      onMounted(load);

      return function render() {
        return h("div", {}, [
          h("h2", { class: "page-title" }, "测厚联检"),
          err.value ? h("div", { class: "alert error" }, err.value) : null,
          quickMsg.value ? h("div", { class: "alert ok" }, quickMsg.value) : null,
          h("div", { class: "grid-3" }, [
            tile("待回样", summary.value.pending_samples),
            tile("空读次数", summary.value.bad_reads),
            tile("均值壁厚", summary.value.avg_wall_mm || "—"),
          ]),
          h("div", { class: "card" }, [
            h("h3", {}, "应力快测时间（glassdraw-11 联检前置）"),
            h("label", {}, "批次 ID"),
            h("input", {
              type: "number",
              value: quickLotId.value,
              onInput: function (e) {
                quickLotId.value = Number(e.target.value);
              },
            }),
            h("div", { class: "toolbar" }, [
              h("button", { onClick: registerQuickTest }, "登记应力快测时间"),
            ]),
            h(
              "p",
              { style: "font-size:0.85rem;color:#5a7a99;margin:0.5rem 0 0" },
              "快测时间空着就说明还没测；此时出窑合格的应力栏不得出现数值。"
            ),
            h(
              "table",
              { class: "data" },
              h("thead", {}, [
                h("tr", {}, [
                  h("th", {}, "批次"),
                  h("th", {}, "快测时间"),
                  h("th", {}, "登记人"),
                  h("th", {}, "合格章"),
                  h("th", {}, "正式应力 MPa"),
                ]),
              ]),
              h(
                "tbody",
                {},
                quickRows.value.map(function (q) {
                  return h("tr", { key: q.lot_id }, [
                    h("td", {}, q.lot_code),
                    h("td", {}, fmtTime(q.quick_test_at)),
                    h("td", {}, q.inspector_name || q.quick_test_inspector_id || "—"),
                    h("td", {}, q.stamp_applied ? "已盖" : "未盖"),
                    h("td", {}, q.official_stress_mpa != null ? Number(q.official_stress_mpa).toFixed(1) : "—"),
                  ]);
                })
              )
            ),
          ]),
          h("div", { class: "card" }, [
            h("h3", {}, "新测壁厚录入"),
            h("label", {}, "样管号"),
            h("input", {
              value: form.value.sample_tube_no,
              onInput: function (e) {
                form.value.sample_tube_no = e.target.value;
              },
            }),
            h("label", {}, "窑位"),
            h("input", {
              value: form.value.kiln_slot_code,
              onInput: function (e) {
                form.value.kiln_slot_code = e.target.value;
              },
            }),
            h("label", {}, "壁厚 mm"),
            h("input", {
              type: "number",
              step: "0.01",
              value: form.value.measured_mm,
              onInput: function (e) {
                form.value.measured_mm = Number(e.target.value);
              },
            }),
            h("label", {}, "仪读状态"),
            h(
              "select",
              {
                value: form.value.gauge_reading_ok ? "1" : "0",
                onChange: function (e) {
                  form.value.gauge_reading_ok = e.target.value === "1";
                },
              },
              [h("option", { value: "1" }, "有效读数"), h("option", { value: "0" }, "空读")]
            ),
            h("button", { onClick: submit }, "登记联检"),
          ]),
          h("div", { class: "card" }, [
            h(
              "table",
              { class: "data" },
              h("thead", {}, [
                h("tr", {}, [
                  h("th", {}, "样管号"),
                  h("th", {}, "窑位"),
                  h("th", {}, "壁厚"),
                  h("th", {}, "状态"),
                  h("th", {}, "操作"),
                ]),
              ]),
              h(
                "tbody",
                {},
                rows.value.map(function (r) {
                  return h("tr", { key: r.id }, [
                    h("td", {}, r.sample_tube_no),
                    h("td", {}, r.kiln_slot_code),
                    h("td", {}, r.measured_mm != null ? r.measured_mm : "—"),
                    h("td", {}, r.status_label || "—"),
                    h(
                      "td",
                      {},
                      !r.sample_returned
                        ? h(
                            "button",
                            { class: "secondary", onClick: function () { markReturn(r.id); } },
                            "样已回"
                          )
                        : "已回"
                    ),
                  ]);
                })
              )
            ),
          ]),
        ]);
      };

      function tile(lbl, num) {
        return h("div", { class: "card stat-tile" }, [
          h("div", { class: "num" }, String(num)),
          h("div", { class: "lbl" }, lbl),
        ]);
      }
    },
  });

  global.GlassGaugesView = GaugesView;
})(window);
