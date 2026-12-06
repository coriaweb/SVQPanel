<template>
  <BaseCard title="PostgreSQL" icon="database" class="pg-card">
    <template #actions>
      <BaseButton v-if="info && info.enabled" variant="primary" size="sm" icon="plus-lg" @click="openCreate">Crear base PostgreSQL</BaseButton>
    </template>

    <div v-if="!info" class="pg-muted"><span class="spinner"></span> Cargando…</div>

    <!-- Componente sin activar -->
    <template v-else-if="!info.enabled">
      <p class="pg-muted">
        PostgreSQL para clientes no está activado en este servidor. Es la base de datos habitual de las aplicaciones
        Rust, Node.js o Python. Se monta en una instancia <b>separada</b> de la que usa el panel (otro puerto), para que
        una aplicación de cliente no pueda afectar al panel ni ver su base de datos. Ocupa unos 100 MB de RAM.
      </p>
      <BaseButton v-if="info.can_install" variant="primary" size="sm" icon="power" :loading="busy === 'install'" @click="install">Activar PostgreSQL para clientes</BaseButton>
      <p v-else class="pg-muted">Pídeselo al administrador del servidor.</p>
    </template>

    <template v-else>
      <div class="pg-conn">
        <span><b>Servidor</b> <code>{{ info.host }}</code></span>
        <span><b>Puerto</b> <code>{{ info.port }}</code></span>
        <span><b>Versión</b> {{ info.full_version || info.version }}</span>
        <span v-if="info.connections != null"><b>Conexiones</b> {{ info.connections }} / {{ info.max_connections }}</span>
        <span v-if="!info.running" class="pg-bad"><i class="bi bi-exclamation-triangle"></i> La instancia está parada</span>
      </div>
      <p class="pg-muted pg-hint">
        Por defecto solo se puede conectar desde este servidor (tus webs y aplicaciones); para entrar desde tu
        equipo con un programa como DBeaver o TablePlus, autoriza tu IP con el botón <i class="bi bi-globe2"></i>. En el <code>.env</code>:
        <code>DATABASE_URL=postgres://USUARIO:CONTRASEÑA@{{ info.host }}:{{ info.port }}/BASE</code>
      </p>

      <table v-if="rows.length" class="pg-table">
        <thead><tr><th>Base de datos</th><th>Usuario</th><th v-if="isAdminOrReseller">Cliente</th><th>Tamaño</th><th>Estado</th><th></th></tr></thead>
        <tbody>
          <tr v-for="r in rows" :key="r.id">
            <td class="mono">{{ r.db_name }}</td>
            <td class="mono">{{ r.db_user }}</td>
            <td v-if="isAdminOrReseller">{{ r.owner_username || r.user_id }}</td>
            <td class="mono">{{ r.size_mb }} MB</td>
            <td><span class="pg-badge" :class="r.is_suspended ? 'pg-badge--bad' : 'pg-badge--ok'">{{ r.is_suspended ? 'Suspendida' : 'Activa' }}</span></td>
            <td class="pg-actions">
              <button class="pg-mini" title="Explorar: ver tablas y ejecutar consultas" :disabled="!!busy || r.is_suspended" @click="exploring = r"><i class="bi bi-table"></i></button>
              <button class="pg-mini" title="Descargar volcado (.sql.gz)" :disabled="!!busy" @click="exportDb(r)"><i class="bi bi-download"></i></button>
              <button class="pg-mini" title="Importar un volcado (sustituye el contenido)" :disabled="!!busy" @click="pickImport(r)">
                <span v-if="busy === 'i' + r.id" class="spinner"></span><i v-else class="bi bi-upload"></i></button>
              <button class="pg-mini" title="Cambiar contraseña" :disabled="!!busy" @click="openPassword(r)"><i class="bi bi-key"></i></button>
              <button class="pg-mini" title="Acceso remoto (IPs autorizadas)" :disabled="!!busy" @click="openRemote(r)"><i class="bi bi-globe2"></i></button>
              <button v-if="isAdminOrReseller" class="pg-mini" :title="r.is_suspended ? 'Reactivar' : 'Suspender'" :disabled="!!busy" @click="toggleSuspend(r)">
                <i class="bi" :class="r.is_suspended ? 'bi-play-circle' : 'bi-pause-circle'"></i></button>
              <button class="pg-mini pg-mini--danger" title="Eliminar" :disabled="!!busy" @click="remove(r)"><i class="bi bi-trash"></i></button>
            </td>
          </tr>
        </tbody>
      </table>
      <p v-else class="pg-muted">Todavía no hay bases de datos PostgreSQL.</p>
      <p class="pg-muted pg-hint"><i class="bi bi-shield-check"></i>
        Estas bases entran en las copias de seguridad del panel (Copias de seguridad) junto con las MariaDB.
        Al importar o restaurar, los datos actuales solo se sustituyen si el volcado se carga entero sin errores.</p>
      <input ref="fileInput" type="file" accept=".sql,.gz,.zst" style="display:none" @change="doImport" />
    </template>

    <!-- Crear -->
    <Modal :is-open="showCreate" title="Nueva base de datos PostgreSQL" @close="showCreate = false">
      <div class="pg-form">
        <label v-if="isAdminOrReseller"><span>Cliente propietario</span>
          <select class="svq-input" v-model.number="form.user_id">
            <option :value="null" disabled>Elige un cliente…</option>
            <option v-for="u in users" :key="u.id" :value="u.id">{{ u.username }}</option>
          </select></label>
        <label><span>Nombre de la base</span>
          <input class="svq-input mono" v-model.trim="form.db_name_suffix" placeholder="tienda" maxlength="32" @input="syncUser" />
          <small class="pg-muted">Se le antepone tu usuario: <code>{{ prefix }}_{{ form.db_name_suffix || 'nombre' }}</code></small></label>
        <label><span>Usuario de la base</span>
          <input class="svq-input mono" v-model.trim="form.db_user_suffix" placeholder="tienda" maxlength="32" @input="userTouched = true" /></label>
        <label><span>Contraseña</span>
          <PasswordField v-model="form.db_password" placeholder="Contraseña del usuario" /></label>
      </div>
      <template #footer>
        <BaseButton variant="ghost" size="sm" @click="showCreate = false">Cancelar</BaseButton>
        <BaseButton variant="primary" size="sm" :loading="busy === 'create'"
                    :disabled="!form.db_name_suffix || !form.db_user_suffix || !form.db_password || (isAdminOrReseller && !form.user_id)"
                    @click="create">Crear</BaseButton>
      </template>
    </Modal>

    <!-- Datos recién creados (la contraseña solo se enseña aquí) -->
    <Modal :is-open="!!created" title="Base de datos creada" @close="created = null">
      <div v-if="created" class="pg-created">
        <p><i class="bi bi-check-circle-fill pg-ok"></i> Guarda estos datos ahora: la contraseña no se vuelve a mostrar.</p>
        <div><span>Servidor</span><code>{{ created.host }}:{{ created.port }}</code></div>
        <div><span>Base</span><code>{{ created.db_name }}</code></div>
        <div><span>Usuario</span><code>{{ created.db_user }}</code></div>
        <div><span>Contraseña</span><code>{{ created.db_password }}</code></div>
        <div><span>DATABASE_URL</span><code class="pg-url">postgres://{{ created.db_user }}:{{ encodeURIComponent(created.db_password) }}@{{ created.host }}:{{ created.port }}/{{ created.db_name }}</code></div>
      </div>
      <template #footer><BaseButton variant="primary" size="sm" @click="created = null">Ya los he guardado</BaseButton></template>
    </Modal>

    <!-- Explorador de tablas y consultas (dentro del panel, sin herramienta externa) -->
    <PgExplorer v-if="exploring" :database="exploring" @close="exploring = null; load()" />

    <!-- Acceso remoto -->
    <Modal :is-open="!!remoteRow" :title="'Acceso remoto a ' + (remoteRow ? remoteRow.db_name : '')" @close="remoteRow = null">
      <p class="pg-muted" style="margin-top:0">
        Autoriza las IPs desde las que quieres conectar con un programa de escritorio. Solo esas IPs llegan al puerto,
        solo a esta base y con su usuario, y la conexión va siempre cifrada. No se admiten rangos ni «todas las IPs».
      </p>
      <div v-if="remote" class="pg-created">
        <div><span>Servidor</span><code>{{ remote.connection.host || 'IP del servidor' }}</code></div>
        <div><span>Puerto</span><code>{{ remote.connection.port }}</code></div>
        <div><span>Base</span><code>{{ remote.connection.database }}</code></div>
        <div><span>Usuario</span><code>{{ remote.connection.user }}</code></div>
        <div><span>SSL</span><code>require</code></div>
      </div>
      <div class="pg-remote-add">
        <input class="svq-input mono" v-model.trim="newIp" placeholder="203.0.113.25" @keyup.enter="addRemote" />
        <BaseButton variant="primary" size="sm" icon="plus-lg" :loading="busy === 'radd'" :disabled="!newIp || !!busy" @click="addRemote">Autorizar IP</BaseButton>
      </div>
      <small class="pg-muted">La primera IP que se autoriza en el servidor (y la última que se quita) reinicia PostgreSQL de clientes: unos segundos de corte para las aplicaciones que lo usan.</small>
      <ul v-if="remote && remote.hosts.length" class="pg-remote-list">
        <li v-for="h in remote.hosts" :key="h.ip">
          <span class="mono">{{ h.ip }}</span>
          <button class="pg-mini pg-mini--danger" title="Revocar" :disabled="!!busy" @click="removeRemote(h.ip)"><i class="bi bi-x-lg"></i></button>
        </li>
      </ul>
      <p v-else-if="remote" class="pg-muted">Ninguna IP autorizada: esta base solo es accesible desde el servidor.</p>
      <template #footer><BaseButton variant="ghost" size="sm" @click="remoteRow = null">Cerrar</BaseButton></template>
    </Modal>

    <!-- Contraseña -->
    <Modal :is-open="!!pwRow" :title="'Cambiar contraseña de ' + (pwRow ? pwRow.db_user : '')" @close="pwRow = null">
      <PasswordField v-model="newPassword" placeholder="Nueva contraseña" />
      <p class="pg-muted pg-hint">Recuerda cambiarla también en el <code>.env</code> de tu aplicación.</p>
      <template #footer>
        <BaseButton variant="ghost" size="sm" @click="pwRow = null">Cancelar</BaseButton>
        <BaseButton variant="primary" size="sm" :loading="busy === 'pw'" :disabled="!newPassword" @click="savePassword">Guardar</BaseButton>
      </template>
    </Modal>
  </BaseCard>
</template>

<script>
import { ref, computed, onMounted } from 'vue'
import api from '../services/api'
import { useMainStore } from '../stores/useMainStore'
import BaseCard from './ui/BaseCard.vue'
import BaseButton from './ui/BaseButton.vue'
import Modal from './Modal.vue'
import PasswordField from './PasswordField.vue'
import PgExplorer from './PgExplorer.vue'

export default {
  name: 'PgDatabases',
  components: { BaseCard, BaseButton, Modal, PasswordField, PgExplorer },
  props: {
    users: { type: Array, default: () => [] },
    isAdminOrReseller: { type: Boolean, default: false },
  },
  setup(props) {
    const store = useMainStore()
    const info = ref(null)
    const rows = ref([])
    const busy = ref('')
    const showCreate = ref(false)
    const created = ref(null)
    const pwRow = ref(null)
    const newPassword = ref('')
    const userTouched = ref(false)
    const fileInput = ref(null)
    const remoteRow = ref(null)
    const exploring = ref(null)
    const remote = ref(null)
    const newIp = ref('')
    let importRow = null
    const form = ref({ user_id: null, db_name_suffix: '', db_user_suffix: '', db_password: '' })

    const ok = (m) => store.showNotification(m, 'success')
    const fail = (e) => store.showNotification('Error: ' + (e.message || 'falló la operación'), 'danger')

    const prefix = computed(() => {
      if (props.isAdminOrReseller) {
        const u = props.users.find(x => x.id === form.value.user_id)
        return u ? u.username : 'cliente'
      }
      return store.currentUser?.username || 'usuario'
    })

    const load = async () => {
      try {
        info.value = (await api.get('/api/pg-databases/info')).data
        rows.value = info.value.enabled ? ((await api.get('/api/pg-databases')).data || []) : []
      } catch (e) { info.value = { enabled: false, can_install: false }; fail(e) }
    }

    const install = async () => {
      if (!confirm('Se creará una segunda instancia de PostgreSQL solo para clientes (unos 100 MB de RAM). La del panel no se toca. ¿Activar?')) return
      busy.value = 'install'
      try { const r = await api.post('/api/pg-databases/install', {}); ok(r.message || 'Activado'); await load() }
      catch (e) { fail(e) } finally { busy.value = '' }
    }

    const openCreate = () => {
      form.value = { user_id: null, db_name_suffix: '', db_user_suffix: '', db_password: '' }
      userTouched.value = false
      showCreate.value = true
    }
    // Por comodidad el usuario se llama como la base, salvo que lo cambien a mano.
    const syncUser = () => { if (!userTouched.value) form.value.db_user_suffix = form.value.db_name_suffix }

    const create = async () => {
      busy.value = 'create'
      try {
        const r = await api.post('/api/pg-databases', { ...form.value })
        showCreate.value = false
        created.value = r.data
        await load()
      } catch (e) { fail(e) } finally { busy.value = '' }
    }

    const openPassword = (r) => { pwRow.value = r; newPassword.value = '' }
    const savePassword = async () => {
      busy.value = 'pw'
      try {
        await api.put(`/api/pg-databases/${pwRow.value.id}/password`, { new_password: newPassword.value })
        ok('Contraseña actualizada'); pwRow.value = null
      } catch (e) { fail(e) } finally { busy.value = '' }
    }

    const toggleSuspend = async (r) => {
      busy.value = 's' + r.id
      try { await api.post(`/api/pg-databases/${r.id}/${r.is_suspended ? 'unsuspend' : 'suspend'}`, {}); await load() }
      catch (e) { fail(e) } finally { busy.value = '' }
    }

    const remove = async (r) => {
      if (!confirm(`¿Eliminar la base de datos "${r.db_name}" y su usuario? Se pierden TODOS sus datos y no se puede deshacer.`)) return
      busy.value = 'd' + r.id
      try { await api.delete(`/api/pg-databases/${r.id}`); ok('Base de datos eliminada'); await load() }
      catch (e) { fail(e) } finally { busy.value = '' }
    }

    const exportDb = async (r) => {
      busy.value = 'e' + r.id
      try {
        const resp = await fetch(`/api/pg-databases/${r.id}/export`, {
          headers: { Authorization: `Bearer ${localStorage.getItem('token') || ''}` } })
        if (!resp.ok) throw new Error('No se pudo generar el volcado')
        const url = URL.createObjectURL(await resp.blob())
        const a = document.createElement('a')
        a.href = url; a.download = `${r.db_name}.sql.gz`; a.click()
        URL.revokeObjectURL(url)
      } catch (e) { fail(e) } finally { busy.value = '' }
    }

    const loadRemote = async () => {
      try { remote.value = (await api.get(`/api/pg-databases/${remoteRow.value.id}/remote-hosts`)).data }
      catch (e) { fail(e) }
    }
    const openRemote = (r) => { remoteRow.value = r; remote.value = null; newIp.value = ''; loadRemote() }
    const addRemote = async () => {
      if (!newIp.value) return
      busy.value = 'radd'
      try {
        const r = await api.post(`/api/pg-databases/${remoteRow.value.id}/remote-hosts`, { ip: newIp.value })
        ok(r.message || 'IP autorizada'); newIp.value = ''; await loadRemote()
      } catch (e) { fail(e) } finally { busy.value = '' }
    }
    const removeRemote = async (ip) => {
      if (!confirm(`¿Revocar el acceso remoto de ${ip}?`)) return
      busy.value = 'rdel'
      try { await api.delete(`/api/pg-databases/${remoteRow.value.id}/remote-hosts/${ip}`); ok('IP revocada'); await loadRemote() }
      catch (e) { fail(e) } finally { busy.value = '' }
    }

    const pickImport = (r) => { importRow = r; fileInput.value.value = ''; fileInput.value.click() }
    const doImport = async (ev) => {
      const f = ev.target.files && ev.target.files[0]
      const r = importRow
      if (!f || !r) return
      if (!confirm(`Se va a SUSTITUIR todo el contenido de "${r.db_name}" por el del archivo "${f.name}". Si el archivo da error al cargarse, la base se queda como está. ¿Continuar?`)) return
      busy.value = 'i' + r.id
      try {
        const body = new FormData()
        body.append('file', f)
        const resp = await fetch(`/api/pg-databases/${r.id}/import`, {
          method: 'POST', body, headers: { Authorization: `Bearer ${localStorage.getItem('token') || ''}` } })
        const data = await resp.json().catch(() => ({}))
        if (!resp.ok) throw new Error(data.detail || data.message || 'No se pudo importar')
        ok(data.message || 'Volcado importado')
        await load()
      } catch (e) { fail(e) } finally { busy.value = '' }
    }

    onMounted(load)
    return { info, rows, exploring, load, fileInput, pickImport, doImport, remoteRow, remote, newIp, openRemote, addRemote, removeRemote, busy, showCreate, created, pwRow, newPassword, userTouched, form, prefix,
             install, openCreate, syncUser, create, openPassword, savePassword, toggleSuspend, remove, exportDb }
  },
}
</script>

<style scoped>
.pg-card { margin-top: 1.5rem; }
.pg-muted { color: var(--text-muted); font-size: .88rem; line-height: 1.5; }
.pg-hint { font-size: .8rem; margin: .5rem 0; }
.pg-conn { display: flex; flex-wrap: wrap; gap: 1.25rem; font-size: .86rem; margin-bottom: .25rem; }
.pg-bad { color: var(--danger); }
.pg-ok { color: var(--success, #16a34a); }
code { background: var(--surface-inset); padding: .05rem .3rem; border-radius: 4px; font-size: .8rem; }
.pg-table { width: 100%; border-collapse: collapse; font-size: .86rem; margin-top: .5rem; }
.pg-table th { text-align: left; font-size: .72rem; text-transform: uppercase; color: var(--text-muted); padding: .4rem .5rem; border-bottom: 1px solid var(--border); }
.pg-table td { padding: .5rem; border-bottom: 1px solid var(--border); }
.pg-actions { white-space: nowrap; text-align: right; }
.pg-mini { background: none; border: 1px solid var(--border); border-radius: var(--radius-sm); width: 30px; height: 30px; cursor: pointer; color: var(--text); margin-left: .25rem; }
.pg-mini:hover:not(:disabled) { background: var(--surface-inset); }
.pg-mini:disabled { opacity: .5; cursor: not-allowed; }
.pg-mini--danger { color: var(--danger); }
.pg-badge { font-size: .75rem; padding: .1rem .45rem; border-radius: 999px; font-weight: 600; }
.pg-badge--ok { background: color-mix(in srgb, var(--success, #16a34a) 15%, transparent); color: var(--success, #16a34a); }
.pg-badge--bad { background: color-mix(in srgb, var(--danger) 15%, transparent); color: var(--danger); }
.pg-form { display: flex; flex-direction: column; gap: .8rem; }
.pg-form label > span { display: block; font-size: .82rem; font-weight: 600; margin-bottom: .25rem; }
.pg-form .svq-input { width: 100%; }
.pg-form small { display: block; margin-top: .25rem; font-size: .78rem; }
.pg-created > div { display: flex; gap: .75rem; padding: .35rem 0; border-bottom: 1px solid var(--border); font-size: .86rem; align-items: baseline; }
.pg-created > div > span { width: 7.5rem; color: var(--text-muted); flex-shrink: 0; }
.pg-url { word-break: break-all; }
.pg-remote-add { display: flex; gap: .5rem; margin: .9rem 0 .4rem; }
.pg-remote-add .svq-input { flex: 1; }
.pg-remote-list { list-style: none; padding: 0; margin: .75rem 0 0; }
.pg-remote-list li { display: flex; justify-content: space-between; align-items: center; padding: .35rem 0; border-bottom: 1px solid var(--border); }
.mono { font-family: var(--font-mono, monospace); }
</style>
