<template>
  <Modal :is-open="true" size="xl" :title="'Explorar ' + database.db_name" @close="$emit('close')">
    <div class="px">
      <!-- Tablas -->
      <aside class="px-side">
        <div class="px-side__head">
          <span>Tablas</span>
          <button class="px-mini" title="Recargar" :disabled="loadingTables" @click="loadTables"><i class="bi bi-arrow-clockwise"></i></button>
        </div>
        <div v-if="loadingTables" class="px-muted"><span class="spinner"></span></div>
        <p v-else-if="!tables.length" class="px-muted">Esta base todavía no tiene tablas.</p>
        <ul v-else class="px-tables">
          <li v-for="t in tables" :key="t.schema + '.' + t.name"
              :class="{ 'px-on': current && current.schema === t.schema && current.name === t.name }"
              @click="openTable(t)" :title="t.kind + ' · ' + fmtSize(t.bytes)">
            <i class="bi" :class="t.kind === 'tabla' ? 'bi-table' : 'bi-eye'"></i>
            <span class="px-tname">{{ t.schema === 'public' ? t.name : t.schema + '.' + t.name }}</span>
            <span class="px-count">{{ t.kind === 'tabla' ? '~' + t.rows_estimate : '' }}</span>
          </li>
        </ul>
      </aside>

      <!-- Consulta y resultado -->
      <section class="px-main">
        <textarea class="svq-input mono px-sql" v-model="sql" rows="4" spellcheck="false"
                  placeholder="SELECT * FROM mi_tabla LIMIT 100;" @keydown.ctrl.enter.prevent="run"></textarea>
        <div class="px-bar">
          <BaseButton variant="primary" size="sm" icon="play-fill" :loading="running" :disabled="!sql.trim()" @click="run">Ejecutar</BaseButton>
          <span class="px-muted">Ctrl+Enter · se ejecuta como <code>{{ database.db_user }}</code> · los cambios son reales</span>
        </div>

        <div v-if="result && result.error" class="px-error"><i class="bi bi-x-octagon-fill"></i><pre>{{ result.error }}</pre></div>
        <template v-else-if="result">
          <div class="px-meta">
            <template v-if="result.columns.length">
              {{ result.rows.length }} fila(s)<template v-if="result.truncated"> (hay más: solo se muestran las primeras {{ result.rows.length }})</template>
            </template>
            <template v-else>{{ result.status || 'Hecho' }}<template v-if="result.row_count >= 0"> · {{ result.row_count }} fila(s) afectada(s)</template></template>
            · {{ result.elapsed_ms }} ms
          </div>
          <div v-if="result.columns.length" class="px-grid">
            <table>
              <thead><tr><th v-for="c in result.columns" :key="c">{{ c }}</th></tr></thead>
              <tbody>
                <tr v-for="(row, i) in result.rows" :key="i">
                  <td v-for="(v, j) in row" :key="j" :class="{ 'px-null': v === null }" :title="v === null ? '' : String(v)">{{ v === null ? 'NULL' : v }}</td>
                </tr>
              </tbody>
            </table>
          </div>
          <div v-if="current && result.columns.length" class="px-bar">
            <BaseButton variant="ghost" size="sm" icon="chevron-left" :disabled="running || offset === 0" @click="page(-1)">Anteriores</BaseButton>
            <BaseButton variant="ghost" size="sm" :disabled="running || result.rows.length < pageSize" @click="page(1)">Siguientes <i class="bi bi-chevron-right"></i></BaseButton>
            <span class="px-muted">Filas {{ offset + 1 }}–{{ offset + result.rows.length }}</span>
          </div>
        </template>
        <p v-else class="px-muted px-hint">Elige una tabla para ver sus filas o escribe una consulta.</p>
      </section>
    </div>
  </Modal>
</template>

<script>
import { ref, onMounted } from 'vue'
import api from '../services/api'
import Modal from './Modal.vue'
import BaseButton from './ui/BaseButton.vue'

export default {
  name: 'PgExplorer',
  components: { Modal, BaseButton },
  props: { database: { type: Object, required: true } },
  emits: ['close'],
  setup(props) {
    const tables = ref([])
    const loadingTables = ref(false)
    const sql = ref('')
    const result = ref(null)
    const running = ref(false)
    const current = ref(null)      // tabla que se está viendo (para paginar)
    const offset = ref(0)
    const pageSize = 100
    const base = `/api/pg-databases/${props.database.id}`

    const loadTables = async () => {
      loadingTables.value = true
      try { tables.value = (await api.get(`${base}/tables`)).data || [] }
      catch (e) { result.value = { error: e.message || 'No se pudieron leer las tablas' } }
      finally { loadingTables.value = false }
    }

    const fetchRows = async () => {
      running.value = true
      try {
        const q = new URLSearchParams({ schema: current.value.schema, table: current.value.name,
                                        offset: String(offset.value), limit: String(pageSize) })
        result.value = (await api.get(`${base}/tables/rows?${q}`)).data
      } catch (e) { result.value = { error: e.message || 'Error' } }
      finally { running.value = false }
    }
    const ident = (s) => '"' + String(s).replace(/"/g, '""') + '"'
    const openTable = (t) => {
      current.value = t; offset.value = 0
      sql.value = `SELECT * FROM ${ident(t.schema)}.${ident(t.name)} LIMIT ${pageSize};`
      fetchRows()
    }
    const page = (dir) => { offset.value = Math.max(0, offset.value + dir * pageSize); fetchRows() }

    const run = async () => {
      if (!sql.value.trim() || running.value) return
      current.value = null       // consulta libre: sin paginación de tabla
      running.value = true
      try {
        result.value = (await api.post(`${base}/query`, { sql: sql.value })).data
        // Si la consulta cambió la estructura, refrescar la lista de tablas.
        if (/^\s*(create|drop|alter|truncate)\b/i.test(sql.value)) loadTables()
      } catch (e) { result.value = { error: e.message || 'Error' } }
      finally { running.value = false }
    }
    const fmtSize = (b) => b >= 1048576 ? (b / 1048576).toFixed(1) + ' MB' : Math.round((b || 0) / 1024) + ' KB'

    onMounted(loadTables)
    return { tables, loadingTables, sql, result, running, current, offset, pageSize,
             loadTables, openTable, page, run, fmtSize }
  },
}
</script>

<style scoped>
.px { display: grid; grid-template-columns: 220px 1fr; gap: 1rem; min-height: 420px; }
.px-side { border-right: 1px solid var(--border); padding-right: .75rem; min-width: 0; }
.px-side__head { display: flex; justify-content: space-between; align-items: center; font-weight: 600; font-size: .85rem; margin-bottom: .4rem; }
.px-tables { list-style: none; margin: 0; padding: 0; max-height: 460px; overflow: auto; }
.px-tables li { display: flex; align-items: center; gap: .4rem; padding: .3rem .4rem; border-radius: var(--radius-sm); cursor: pointer; font-size: .82rem; }
.px-tables li:hover { background: var(--surface-inset); }
.px-tables li.px-on { background: color-mix(in srgb, var(--color-primary) 12%, transparent); }
.px-tname { flex: 1; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; font-family: var(--font-mono, monospace); }
.px-count { color: var(--text-muted); font-size: .72rem; }
.px-main { min-width: 0; }
.px-sql { width: 100%; font-size: .82rem; resize: vertical; }
.px-bar { display: flex; align-items: center; gap: .6rem; flex-wrap: wrap; margin: .5rem 0; }
.px-muted { color: var(--text-muted); font-size: .8rem; }
.px-hint { margin-top: 1rem; }
.px-meta { font-size: .8rem; color: var(--text-muted); margin-bottom: .35rem; }
.px-error { display: flex; gap: .5rem; padding: .6rem .75rem; border-radius: var(--radius-md); border: 1px solid color-mix(in srgb, var(--danger) 40%, var(--border)); background: color-mix(in srgb, var(--danger) 7%, transparent); color: var(--danger); }
.px-error pre { margin: 0; white-space: pre-wrap; font-size: .8rem; font-family: var(--font-mono, monospace); }
.px-grid { overflow: auto; max-height: 380px; border: 1px solid var(--border); border-radius: var(--radius-md); }
.px-grid table { border-collapse: collapse; font-size: .78rem; width: max-content; min-width: 100%; }
.px-grid th { position: sticky; top: 0; background: var(--surface-inset); text-align: left; padding: .35rem .6rem; border-bottom: 1px solid var(--border); white-space: nowrap; }
.px-grid td { padding: .3rem .6rem; border-bottom: 1px solid var(--border); max-width: 320px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; font-family: var(--font-mono, monospace); }
.px-null { color: var(--text-muted); font-style: italic; }
.px-mini { background: none; border: 1px solid var(--border); border-radius: var(--radius-sm); width: 26px; height: 26px; cursor: pointer; color: var(--text); }
code { background: var(--surface-inset); padding: .05rem .3rem; border-radius: 4px; font-size: .78rem; }
.mono { font-family: var(--font-mono, monospace); }
@media (max-width: 800px) { .px { grid-template-columns: 1fr; } .px-side { border-right: 0; padding-right: 0; } .px-tables { max-height: 160px; } }
</style>
