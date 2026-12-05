<template>
  <BaseCard title="Aplicación" icon="cpu">
    <template #actions>
      <BaseButton variant="ghost" size="sm" icon="arrow-clockwise" :loading="loading" @click="load">Refrescar</BaseButton>
    </template>

    <div v-if="errorMsg && !data" class="am-error"><i class="bi bi-exclamation-triangle"></i> {{ errorMsg }}</div>
    <div v-else-if="!data" class="am-loading"><span class="spinner"></span> Cargando…</div>

    <template v-else>
      <p class="dd-muted am-intro">
        Un dominio de tipo <b>aplicación</b> no usa PHP: ejecuta un programa propio (Rust, Go, Node.js…) que se
        queda siempre en marcha. El panel lo arranca como el usuario del dominio, lo vuelve a levantar si se cae y
        pone nginx delante con el SSL y las protecciones de siempre.
      </p>

      <!-- Estado -->
      <template v-if="data.is_app">
        <div class="am-summary">
          <div class="am-stat"><span class="am-stat__k">Estado</span>
            <span class="am-badge" :class="'am-badge--' + state.cls">{{ state.label }}</span></div>
          <div class="am-stat"><span class="am-stat__k">Memoria</span>
            <span class="am-stat__v mono">{{ st.memory_mb != null ? st.memory_mb + ' MB' : '—' }}
              <small class="dd-muted">/ {{ data.config.memory }} MB</small></span></div>
          <div class="am-stat"><span class="am-stat__k">Reinicios</span><span class="am-stat__v mono">{{ st.restarts ?? '—' }}</span></div>
          <div class="am-stat"><span class="am-stat__k">Puerto local</span><span class="am-stat__v mono">{{ data.config.port }}</span></div>
        </div>
        <div v-if="st.active === 'active' && st.since" class="dd-muted am-since">En marcha desde {{ st.since }}</div>
        <div class="am-actions">
          <BaseButton variant="ghost" size="sm" icon="play-fill" :disabled="!!busy" :loading="busy === 'start'" @click="op('start')">Arrancar</BaseButton>
          <BaseButton variant="primary" size="sm" icon="arrow-repeat" :disabled="!!busy" :loading="busy === 'restart'" @click="op('restart')">Reiniciar</BaseButton>
          <BaseButton variant="ghost" size="sm" icon="stop-fill" :disabled="!!busy" :loading="busy === 'stop'" @click="confirmStop">Parar</BaseButton>
        </div>
        <small class="dd-muted am-hint">Tras subir una versión nueva del programa, pulsa «Reiniciar» para que se cargue. Arrancar, reiniciar y parar actúan también sobre los procesos extra.</small>

        <table v-if="procs.length" class="am-table">
          <thead><tr><th>Proceso extra</th><th>Tipo</th><th>Estado</th><th>Memoria</th><th>Detalle</th></tr></thead>
          <tbody>
            <tr v-for="p in procs" :key="p.name">
              <td class="mono">{{ p.name }}</td>
              <td>{{ p.type === 'timer' ? 'Tarea programada' : 'Permanente' }}</td>
              <td><span class="am-badge" :class="'am-badge--' + procState(p).cls">{{ procState(p).label }}</span></td>
              <td class="mono">{{ p.memory_mb != null && p.active === 'active' ? p.memory_mb + ' MB' : '—' }}</td>
              <td class="dd-muted">
                <template v-if="p.type === 'timer'">Última: {{ p.last_run || 'aún no' }}<template v-if="p.next_run"> · Próxima: {{ p.next_run }}</template></template>
                <template v-else>{{ p.restarts }} reinicio(s)</template>
              </td>
            </tr>
          </tbody>
        </table>
      </template>
      <div v-else class="am-off"><i class="bi bi-info-circle"></i> Este dominio es una web PHP normal.</div>

      <div v-if="warning" class="am-warn"><i class="bi bi-exclamation-triangle-fill"></i><div>{{ warning }}</div></div>

      <!-- Configuración (solo admin en esta fase) -->
      <template v-if="data.can_configure">
        <div class="am-section">Configuración</div>
        <div v-if="!data.is_admin && data.plan" class="am-plan dd-muted">
          <i class="bi bi-info-circle"></i>
          Tu plan: {{ data.plan.apps_used }} de {{ data.plan.apps_limit }} aplicación(es) en uso ·
          memoria reservada {{ data.plan.memory_used }} MB<template v-if="data.plan.app_memory_mb"> de {{ data.plan.app_memory_mb }} MB</template>.
          Esta configuración reserva <b>{{ formMemory }} MB</b>.
        </div>
        <div class="am-presets">
          <span class="dd-muted">Rellenar con:</span>
          <button v-for="p in data.presets" :key="p.key" type="button" class="am-chip" :disabled="!!busy" @click="applyPreset(p)">{{ p.label }}</button>
        </div>
        <div class="am-form">
          <label class="app-field"><span>Carpeta de la aplicación</span>
            <input class="svq-input mono" v-model.trim="form.dir" placeholder="public_html" />
            <small class="dd-muted">Relativa a la raíz del dominio; dentro de <code>public_html/</code> o <code>private/</code>.</small></label>
          <label class="app-field"><span>Carpeta de estáticos</span>
            <input class="svq-input mono" v-model.trim="form.static_dir" placeholder="public" />
            <small class="dd-muted">Dentro de la carpeta de la aplicación. nginx sirve SOLO esta carpeta (CSS, JS, imágenes); el resto va al programa. Vacía = todo va al programa.</small></label>
          <label class="app-field am-form__wide"><span>Comando de arranque</span>
            <input class="svq-input mono" v-model.trim="form.command" placeholder="./mi-app serve --host 127.0.0.1 --port {port}" />
            <small class="dd-muted">
              Se ejecuta en la carpeta de la aplicación. <code>{port}</code> se sustituye por el puerto asignado
              (también llega en la variable <code>PORT</code>); el programa debe escuchar en <code>127.0.0.1</code> y en ese puerto.
              No pasa por una shell: nada de <code>&amp;&amp;</code>, tuberías ni <code>VAR=valor</code> delante.
            </small></label>
          <label class="app-field"><span>Memoria máxima</span>
            <select class="svq-input" v-model.number="form.memory">
              <option v-for="m in data.memory_options" :key="m" :value="m">{{ m >= 1024 ? m / 1024 + ' GB' : m + ' MB' }}</option>
            </select></label>
        </div>

        <div class="am-subsection">Procesos extra <span class="dd-muted">(opcional, máx. {{ data.max_processes }})</span></div>
        <p class="dd-muted am-hint" style="margin-top:0">
          Otros comandos que acompañan a la aplicación, en su misma carpeta: uno <b>permanente</b> (un worker de cola)
          o una <b>tarea programada</b> que se lanza cada cierto tiempo (el planificador). Si una ejecución se alarga, la siguiente espera.
        </p>
        <div v-for="(p, i) in form.processes" :key="i" class="am-proc">
          <input class="svq-input mono am-proc__name" v-model.trim="p.name" placeholder="nombre" maxlength="20" />
          <select class="svq-input am-proc__type" v-model="p.type">
            <option value="service">Permanente</option>
            <option value="timer">Tarea programada</option>
          </select>
          <select v-if="p.type === 'timer'" class="svq-input am-proc__every" v-model="p.every">
            <option v-for="e in data.every_options" :key="e" :value="e">{{ everyLabel(e) }}</option>
          </select>
          <input class="svq-input mono am-proc__cmd" v-model.trim="p.command" placeholder="./mi-app queue:work" />
          <select class="svq-input am-proc__mem" v-model.number="p.memory">
            <option v-for="m in data.memory_options" :key="m" :value="m">{{ m >= 1024 ? m / 1024 + ' GB' : m + ' MB' }}</option>
          </select>
          <button type="button" class="am-mini" title="Quitar" @click="form.processes.splice(i, 1)"><i class="bi bi-trash"></i></button>
        </div>
        <BaseButton v-if="form.processes.length < data.max_processes" variant="ghost" size="sm" icon="plus-lg" @click="addProc">Añadir proceso</BaseButton>

        <div class="am-actions">
          <BaseButton v-if="!data.is_app" variant="primary" size="sm" icon="rocket-takeoff" :loading="busy === 'save'" :disabled="!!busy || !form.command" @click="save(true)">Convertir en aplicación</BaseButton>
          <template v-else>
            <BaseButton variant="primary" size="sm" icon="save" :loading="busy === 'save'" :disabled="!!busy || !dirty" @click="save(true)">Guardar y reiniciar</BaseButton>
            <BaseButton variant="danger" size="sm" icon="arrow-counterclockwise" :disabled="!!busy" @click="confirmDisable">Volver a web PHP</BaseButton>
          </template>
        </div>
      </template>
      <p v-else-if="!data.is_app" class="dd-muted am-hint">{{ data.cannot_reason || 'Convertir un dominio en aplicación lo hace el administrador del servidor.' }}</p>

      <!-- Salida -->
      <template v-if="data.is_app">
        <div class="am-section">Archivo .env</div>
        <p class="dd-muted am-hint" style="margin-top:0">
          Configuración de la aplicación (base de datos, claves…). Se comprueba el formato antes de guardar y se deja
          copia en <code>.env.svqpanel.bak</code>. Los cambios se aplican al reiniciar.
        </p>
        <div v-if="!envRevealed" class="am-envhidden">
          <i class="bi bi-eye-slash"></i>
          <div>Contiene contraseñas y claves: se oculta para que no queden a la vista en pantalla.</div>
          <BaseButton variant="subtle" size="sm" icon="eye" :loading="envLoading" @click="revealEnv">Mostrar y editar</BaseButton>
        </div>
        <template v-else>
          <textarea class="svq-input mono am-env" v-model="envText" spellcheck="false" rows="18"></textarea>
          <div class="am-actions">
            <BaseButton variant="primary" size="sm" icon="save" :loading="busy === 'env-restart'" :disabled="!!busy || envText === envOrig" @click="saveEnv(true)">Guardar y reiniciar</BaseButton>
            <BaseButton variant="ghost" size="sm" :loading="busy === 'env'" :disabled="!!busy || envText === envOrig" @click="saveEnv(false)">Solo guardar</BaseButton>
            <BaseButton variant="ghost" size="sm" :disabled="!!busy || envText === envOrig" @click="envText = envOrig">Descartar</BaseButton>
            <BaseButton variant="ghost" size="sm" icon="eye-slash" @click="envRevealed = false">Ocultar</BaseButton>
          </div>
        </template>

        <div class="am-section">Salida</div>
        <div class="am-actions" style="margin-top:0">
          <select class="svq-input" style="max-width:16rem" v-model="logProc" @change="loadLog">
            <option value="">Programa principal</option>
            <option v-for="p in procs" :key="p.name" :value="p.name">{{ p.name }}</option>
          </select>
          <BaseButton variant="ghost" size="sm" icon="journal-text" :loading="logLoading" @click="loadLog">{{ log === null ? 'Ver salida' : 'Recargar' }}</BaseButton>
        </div>
        <pre v-if="log !== null" class="am-log mono">{{ log || 'Sin salida todavía.' }}</pre>
      </template>
    </template>
  </BaseCard>
</template>

<script>
import { ref, computed, onMounted } from 'vue'
import { useRoute } from 'vue-router'
import api from '../services/api'
import { useMainStore } from '../stores/useMainStore'
import BaseCard from './ui/BaseCard.vue'
import BaseButton from './ui/BaseButton.vue'

export default {
  name: 'AppManager',
  components: { BaseCard, BaseButton },
  props: { domainId: { type: [Number, String], default: null } },
  emits: ['changed'],
  setup(props, { emit }) {
    const store = useMainStore()
    const route = useRoute()
    // DomainDetail no expone domainId a su template: se cae al id de la ruta.
    const did = computed(() => {
      const n = parseInt(props.domainId, 10)
      return Number.isInteger(n) ? n : parseInt(route.params.id, 10)
    })

    const data = ref(null)
    const loading = ref(false)
    const errorMsg = ref('')
    const busy = ref('')
    const warning = ref('')
    const form = ref({ dir: 'public_html', static_dir: '', command: '', memory: 512, processes: [] })
    const orig = ref('')
    const log = ref(null)
    const logLoading = ref(false)
    const logProc = ref('')
    const envText = ref('')
    const envOrig = ref('')
    const envRevealed = ref(false)
    const envLoading = ref(false)
    const procs = computed(() => data.value?.status?.processes || [])
    const procState = (p) => {
      if (p.type === 'timer') {
        if (p.timer_active !== 'active') return { cls: 'off', label: 'Parada' }
        if (p.active === 'activating' || p.active === 'active') return { cls: 'warn', label: 'Ejecutando' }
        if (p.last_exit != null && p.last_exit !== 0) return { cls: 'bad', label: 'Último fallo (' + p.last_exit + ')' }
        return { cls: 'ok', label: 'Programada' }
      }
      if (p.active === 'active') return { cls: 'ok', label: 'En marcha' }
      if (p.active === 'activating') return { cls: 'warn', label: 'Arrancando' }
      if (p.active === 'failed') return { cls: 'bad', label: 'Fallando' }
      return { cls: 'off', label: 'Parado' }
    }
    const everyLabel = (e) => ({ '1m': 'Cada minuto', '5m': 'Cada 5 min', '15m': 'Cada 15 min', '1h': 'Cada hora', '1d': 'Cada día' }[e] || e)
    const addProc = () => form.value.processes.push({ name: '', type: 'service', every: '1m', command: '', memory: 256 })

    const st = computed(() => data.value?.status || {})
    const state = computed(() => {
      const a = st.value.active
      if (a === 'active') return { cls: 'ok', label: 'En marcha' }
      if (a === 'activating') return { cls: 'warn', label: 'Arrancando' }
      if (a === 'failed') return { cls: 'bad', label: 'Fallando' }
      return { cls: 'off', label: 'Parada' }
    })
    const dirty = computed(() => JSON.stringify(form.value) !== orig.value)
    const formMemory = computed(() => (form.value.memory || 0) +
      (form.value.processes || []).reduce((s, p) => s + (p.memory || 0), 0))

    const setData = (d) => {
      data.value = d
      const c = d.config || {}
      form.value = { dir: c.dir || 'public_html', static_dir: c.static_dir || '', command: c.command || '', memory: c.memory || 512,
                     processes: (c.processes || []).map(p => ({ every: '1m', ...p })) }
      orig.value = JSON.stringify(form.value)
      warning.value = d.warning || ''
    }
    const load = async () => {
      loading.value = true; errorMsg.value = ''
      try { const r = await api.getApplication(did.value); setData(r.data) }
      catch (e) { errorMsg.value = e.message || 'No se pudo cargar' }
      finally { loading.value = false }
    }
    const fail = (e) => store.showNotification('Error: ' + (e.message || 'falló la operación').split('\n')[0], 'danger')

    const applyPreset = (p) => {
      form.value = { ...form.value, dir: p.dir, static_dir: p.static_dir, command: p.command,
                     processes: (p.processes || []).map(x => ({ every: '1m', ...x })) }
    }

    const save = async (enabled) => {
      busy.value = 'save'
      try {
        const r = await api.saveApplication(did.value, { ...form.value, enabled })
        setData(r.data)
        store.showNotification(r.data?.output || 'Guardado', r.data?.warning ? 'warning' : 'success')
        emit('changed')
        if (r.data?.warning) loadLog()
      } catch (e) { fail(e) } finally { busy.value = '' }
    }
    const confirmDisable = () => {
      if (!confirm('Se parará el programa y el dominio volverá a servir PHP desde su carpeta web. Los archivos no se tocan. ¿Continuar?')) return
      save(false)
    }
    const op = async (o) => {
      busy.value = o
      try {
        const r = await api.applicationOp(did.value, o)
        const keep = form.value
        setData(r.data)
        form.value = keep
        store.showNotification(r.data?.output || 'Hecho', r.data?.warning ? 'warning' : 'success')
        if (r.data?.warning || log.value !== null) loadLog()
      } catch (e) { fail(e) } finally { busy.value = '' }
    }
    const confirmStop = () => {
      if (!confirm('La web dejará de responder (error 502) hasta que la arranques de nuevo. ¿Parar la aplicación?')) return
      op('stop')
    }
    const loadLog = async () => {
      logLoading.value = true
      try { const r = await api.getApplicationLog(did.value, 200, logProc.value); log.value = r.data?.content || '' }
      catch (e) { fail(e) } finally { logLoading.value = false }
    }

    const revealEnv = async () => {
      envLoading.value = true
      try {
        const r = await api.getApplicationEnv(did.value)
        envText.value = envOrig.value = r.data?.content || ''
        envRevealed.value = true
      } catch (e) { fail(e) } finally { envLoading.value = false }
    }
    const saveEnv = async (restart) => {
      busy.value = restart ? 'env-restart' : 'env'
      try {
        const r = await api.saveApplicationEnv(did.value, envText.value, restart)
        envOrig.value = envText.value
        const keep = form.value
        setData(r.data)
        form.value = keep
        store.showNotification(r.data?.output || '.env guardado', r.data?.warning ? 'warning' : 'success')
        if (r.data?.warning) loadLog()
      } catch (e) { fail(e) } finally { busy.value = '' }
    }

    onMounted(load)
    return { data, loading, errorMsg, busy, warning, form, dirty, formMemory, st, state, log, logLoading, logProc,
             procs, procState, everyLabel, addProc, envText, envOrig, envRevealed, envLoading, revealEnv, saveEnv,
             load, applyPreset, save, confirmDisable, op, confirmStop, loadLog }
  },
}
</script>

<style scoped>
.am-loading, .am-error { display:flex; align-items:center; gap:.5rem; padding:.75rem 0; color: var(--text-muted); }
.am-error { color: var(--danger); }
.am-intro { font-size:.88rem; line-height:1.5; margin:0 0 1rem; }
.am-summary { display:grid; grid-template-columns: repeat(auto-fit, minmax(140px,1fr)); gap:.5rem; margin-bottom:.5rem; }
.am-stat { background: var(--surface-inset); border:1px solid var(--border); border-radius: var(--radius-md); padding:.5rem .75rem; }
.am-stat__k { display:block; font-size:.72rem; text-transform:uppercase; letter-spacing:.04em; color: var(--text-muted); margin-bottom:.15rem; }
.am-stat__v { font-weight:600; }
.am-since { font-size:.8rem; margin-bottom:.5rem; }
.am-badge { font-size:.78rem; padding:.1rem .5rem; border-radius:999px; font-weight:600; }
.am-badge--ok { background: color-mix(in srgb, var(--success, #16a34a) 15%, transparent); color: var(--success, #16a34a); }
.am-badge--warn { background: color-mix(in srgb, var(--warning, #d97706) 15%, transparent); color: var(--warning, #d97706); }
.am-badge--bad { background: color-mix(in srgb, var(--danger) 15%, transparent); color: var(--danger); }
.am-badge--off { background: var(--surface-inset); color: var(--text-muted); border:1px solid var(--border); }
.am-actions { display:flex; gap:.5rem; flex-wrap:wrap; margin-top:.6rem; }
.am-hint { display:block; margin-top:.5rem; font-size:.8rem; }
.am-off { display:flex; gap:.5rem; align-items:center; font-size:.88rem; color: var(--text-muted); }
.am-warn { display:flex; gap:.5rem; align-items:flex-start; font-size:.84rem; line-height:1.45; padding:.6rem .75rem; margin-top:.75rem; border-radius: var(--radius-md); border:1px solid color-mix(in srgb, var(--warning, #d97706) 40%, var(--border)); background: color-mix(in srgb, var(--warning, #d97706) 10%, transparent); }
.am-warn > i { color: var(--warning, #d97706); margin-top:.1rem; }
.am-section { font-weight:600; font-size:.9rem; margin:1.25rem 0 .5rem; padding-top:1rem; border-top:1px solid var(--border); }
.am-plan { font-size:.82rem; line-height:1.45; margin-bottom:.75rem; }
.am-presets { display:flex; flex-wrap:wrap; gap:.4rem; align-items:center; margin-bottom:.75rem; font-size:.84rem; }
.am-chip { background: var(--surface); border:1px solid var(--border); border-radius: var(--radius-md); padding:.25rem .6rem; font-size:.82rem; color: var(--text); cursor:pointer; }
.am-chip:hover:not(:disabled) { background: var(--surface-inset); }
.am-form { display:grid; grid-template-columns: repeat(auto-fit, minmax(240px,1fr)); gap:.75rem; }
.am-form__wide { grid-column: 1 / -1; }
.am-form .app-field span { display:block; font-size:.82rem; font-weight:600; margin-bottom:.25rem; }
.am-form .svq-input { width:100%; }
.am-form small { display:block; margin-top:.3rem; font-size:.78rem; line-height:1.4; }
code { background: var(--surface-inset); padding:.05rem .3rem; border-radius:4px; font-size:.78rem; }
.am-table { width:100%; border-collapse:collapse; font-size:.84rem; margin-top:.9rem; }
.am-table th { text-align:left; font-size:.72rem; text-transform:uppercase; color: var(--text-muted); padding:.4rem .5rem; border-bottom:1px solid var(--border); }
.am-table td { padding:.45rem .5rem; border-bottom:1px solid var(--border); }
.am-subsection { font-weight:600; font-size:.86rem; margin:1.1rem 0 .4rem; }
.am-proc { display:flex; flex-wrap:wrap; gap:.4rem; align-items:center; margin-bottom:.45rem; }
.am-proc__name { width:8rem; }
.am-proc__type { width:11rem; }
.am-proc__every { width:8.5rem; }
.am-proc__cmd { flex:1; min-width:14rem; }
.am-proc__mem { width:6.5rem; }
.am-mini { background:none; border:1px solid var(--border); border-radius: var(--radius-sm); width:32px; height:32px; cursor:pointer; color: var(--danger); }
.am-mini:hover { background: color-mix(in srgb, var(--danger) 10%, transparent); }
.am-envhidden { display:flex; gap:.75rem; align-items:center; padding:.9rem; border:1px dashed var(--border); border-radius: var(--radius-md); font-size:.86rem; }
.am-envhidden > div { flex:1; }
.am-env { width:100%; font-size:.8rem; line-height:1.45; resize:vertical; }
.am-log { margin:.5rem 0 0; max-height:420px; overflow:auto; font-size:.76rem; line-height:1.4; background: var(--surface-inset); border:1px solid var(--border); border-radius: var(--radius-md); padding:.6rem .75rem; white-space:pre-wrap; word-break:break-word; }
.mono { font-family: var(--font-mono, monospace); }
</style>
