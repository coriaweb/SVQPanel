/**
 * API Client for SVQPanel
 */

const API_BASE_URL = ''

class APIClient {
  constructor(baseURL = API_BASE_URL) {
    this.baseURL = baseURL
    this.token = localStorage.getItem('token')
  }

  getHeaders() {
    const headers = {
      'Content-Type': 'application/json'
    }
    const token = localStorage.getItem('token') || this.token
    if (token) {
      headers['Authorization'] = `Bearer ${token}`
    }
    return headers
  }

  async request(endpoint, options = {}) {
    const url = `${this.baseURL}${endpoint}`
    const { skipAuthRedirect = false, ...restOptions } = options
    const config = {
      headers: this.getHeaders(),
      ...restOptions
    }

    try {
      const response = await fetch(url, config)

      // 204 No Content no tiene body
      let data = null
      if (response.status !== 204) {
        const contentType = response.headers.get('content-type') || ''
        if (contentType.includes('application/json')) {
          data = await response.json()
        } else {
          // El endpoint /api devolvió algo que no es JSON (normalmente el
          // index.html del SPA o una página de error de nginx). Suele significar
          // que el backend FastAPI no está respondiendo o el proxy /api no llega.
          await response.text()  // drenar el body
          throw new Error(
            'La API no respondió correctamente (no es JSON). ' +
            'Comprueba que el backend de SVQPanel está en ejecución.'
          )
        }
      }

      if (!response.ok) {
        // Si es 401, limpiar token y redirigir a login (excepto en el propio endpoint de login).
        // Se deja una marca en sessionStorage para que la pantalla de login pueda
        // explicar POR QUÉ está ahí: sin ella, al usuario se le cierra la sesión a
        // mitad de trabajo y aparece el login "de la nada", que se lee como un fallo
        // del panel o como que su contraseña ha dejado de valer.
        if (response.status === 401 && !skipAuthRedirect) {
          // Dentro de una cuenta de cliente ("entrar como"): si esa sesión
          // caduca o se invalida, volver a la cuenta propia, no al login.
          if (this.restoreImpersonationOrigin()) {
            window.location.href = '/users'
            throw new Error('La sesión como cliente ha terminado.')
          }
          localStorage.removeItem('token')
          localStorage.removeItem('user')
          try { sessionStorage.setItem('sessionExpired', '1') } catch (e) { /* modo privado */ }
          window.location.href = '/login'
          throw new Error('Sesión expirada. Por favor inicia sesión nuevamente.')
        }
        // El panel usa {"status":"error","message":"..."} en el handler global.
        // FastAPI también puede devolver {"detail": "..."} o {"detail": [...]} (validación Pydantic).
        let errorMessage
        if (Array.isArray(data?.detail)) {
          errorMessage = data.detail.map(e => `${e.loc?.slice(-1)[0] ?? ''}: ${e.msg}`).join(' | ')
        } else {
          errorMessage = data?.message || data?.detail || `Error ${response.status}`
        }
        const err = new Error(errorMessage)
        err.status = response.status   // p. ej. 409 = pedir confirmación
        throw err
      }

      return data
    } catch (error) {
      if (!(options.silent)) console.error('API Error:', error)
      throw error
    }
  }

  async get(endpoint) {
    return this.request(endpoint, { method: 'GET' })
  }

  async post(endpoint, body) {
    return this.request(endpoint, {
      method: 'POST',
      body: JSON.stringify(body)
    })
  }

  async put(endpoint, body) {
    return this.request(endpoint, {
      method: 'PUT',
      body: JSON.stringify(body)
    })
  }

  async delete(endpoint) {
    return this.request(endpoint, { method: 'DELETE' })
  }

  // ── Entrar como cliente (impersonación) ──────────────────────────────────
  // Se guarda la sesión propia (token + user) en 'svq_imp_origin' y se pasa a
  // la del cliente. "Volver" restaura la guardada. El token del cliente lleva
  // la marca imp y el backend lo revalida en cada petición.
  async impersonate(userId) {
    const r = await this.post(`/api/auth/impersonate/${userId}`, {})
    // Si ya estábamos dentro de otra cuenta (admin → reseller → su cliente), se
    // CAMBIA de cuenta: se conserva la sesión ORIGINAL guardada (la del admin),
    // para que "Volver a mi cuenta" lleve a ella y no a la cuenta intermedia.
    if (!localStorage.getItem('svq_imp_origin')) {
      localStorage.setItem('svq_imp_origin', JSON.stringify({
        token: localStorage.getItem('token'),
        user:  JSON.parse(localStorage.getItem('user') || 'null'),
      }))
    }
    localStorage.setItem('token', r.access_token)
    localStorage.setItem('user', JSON.stringify({
      id: r.user_id, username: r.username, email: r.email,
      role: r.role, is_admin: r.is_admin, impersonator: r.impersonator,
    }))
    this.token = r.access_token
    return r
  }

  /** Restaura la sesión propia guardada. true si había una que restaurar. */
  restoreImpersonationOrigin() {
    let origin = null
    try { origin = JSON.parse(localStorage.getItem('svq_imp_origin') || 'null') } catch (e) { /* corrupto */ }
    localStorage.removeItem('svq_imp_origin')
    if (!origin?.token) return false
    localStorage.setItem('token', origin.token)
    localStorage.setItem('user', JSON.stringify(origin.user))
    this.token = origin.token
    return true
  }

  async endImpersonation() {
    // Auditar la salida (con el token del cliente aún activo); si falla, da igual.
    try { await this.request('/api/auth/impersonate-end', { method: 'POST', skipAuthRedirect: true, silent: true }) } catch (e) { /* nada */ }
    return this.restoreImpersonationOrigin()
  }

  // Users
  getUsers(skip = 0, limit = 100, userId = null, parentId = null) {
    let url = `/api/users?skip=${skip}&limit=${limit}`
    if (userId) url += `&user_id=${userId}`
    if (parentId) url += `&parent_id=${parentId}`
    return this.get(url)
  }

  getUser(userId) {
    return this.get(`/api/users/${userId}`)
  }

  createUser(userData) {
    return this.post('/api/users', userData)
  }

  updateUser(userId, userData) {
    return this.put(`/api/users/${userId}`, userData)
  }

  deleteUser(userId) {
    return this.delete(`/api/users/${userId}`)
  }

  // Domains
  getDomains(userId = null, skip = 0, limit = 1000) {
    let endpoint = `/api/domains?skip=${skip}&limit=${limit}`
    if (userId) {
      endpoint += `&user_id=${userId}`
    }
    return this.get(endpoint)
  }

  getDomain(domainId) {
    return this.get(`/api/domains/${domainId}`)
  }

  createDomain(domainData) {
    return this.post('/api/domains', domainData)
  }

  updateDomain(domainId, domainData) {
    return this.put(`/api/domains/${domainId}`, domainData)
  }

  deleteDomain(domainId) {
    return this.delete(`/api/domains/${domainId}`)
  }

  // «Descargar sitio»: el servidor prepara el .tar.gz en segundo plano (una web
  // de varios GB tarda minutos); aquí se consulta el progreso cada 2 s y, al
  // terminar, el navegador lo baja con una navegación normal (directo a disco,
  // no como blob en memoria). onProgress recibe el estado del trabajo.
  async downloadDomainSite(domainId, onProgress = () => {}) {
    let job = (await this.post(`/api/domains/${domainId}/download`)).data
    while (job.state === 'running') {
      onProgress(job)
      await new Promise(r => setTimeout(r, 2000))
      job = (await this.get(`/api/domains/${domainId}/download/${job.id}`)).data
    }
    if (job.state !== 'ready') throw new Error(job.error || 'No se pudo preparar la descarga')
    onProgress(job)
    const a = document.createElement('a')
    a.href = `${this.baseURL}/api/site-downloads/${job.id}/${job.token}`
    a.download = job.filename
    document.body.appendChild(a); a.click(); a.remove()
    return job
  }

  suspendDomain(domainId) {
    return this.post(`/api/domains/${domainId}/suspend`)
  }

  unsuspendDomain(domainId) {
    return this.post(`/api/domains/${domainId}/unsuspend`)
  }

  // File Manager
  getFileManagerDomains() {
    return this.get('/api/file-manager/domains')
  }

  listDomainFiles(domainId, path = '') {
    return this.get(`/api/file-manager/domains/${domainId}/files?path=${encodeURIComponent(path || '')}`)
  }

  readDomainFile(domainId, path) {
    return this.get(`/api/file-manager/domains/${domainId}/file?path=${encodeURIComponent(path)}`)
  }

  writeDomainFile(domainId, path, content) {
    return this.put(`/api/file-manager/domains/${domainId}/file?path=${encodeURIComponent(path)}`, { content })
  }

  createDomainDirectory(domainId, path, name) {
    return this.post(`/api/file-manager/domains/${domainId}/mkdir`, { path, name })
  }

  renameDomainEntry(domainId, path, newName) {
    return this.post(`/api/file-manager/domains/${domainId}/rename`, { path, new_name: newName })
  }

  deleteDomainEntry(domainId, path) {
    return this.post(`/api/file-manager/domains/${domainId}/delete`, { path })
  }

  /**
   * Sube archivos con soporte de progreso real vía XMLHttpRequest.
   * @param {number} domainId
   * @param {string} path  - carpeta destino relativa
   * @param {FileList|File[]} files
   * @param {(percent: number) => void} [onProgress] - callback 0–100
   */
  uploadDomainFiles(domainId, path, files, onProgress = null, overwrite = true) {
    return new Promise((resolve, reject) => {
      const formData = new FormData()
      formData.append('path', path || '')
      formData.append('overwrite', overwrite ? 'true' : 'false')
      Array.from(files || []).forEach(file => formData.append('files', file))

      const xhr = new XMLHttpRequest()
      xhr.open('POST', `/api/file-manager/domains/${domainId}/upload`)
      xhr.setRequestHeader('Authorization', `Bearer ${localStorage.getItem('token') || this.token}`)

      if (onProgress) {
        xhr.upload.addEventListener('progress', (e) => {
          if (e.lengthComputable) onProgress(Math.round((e.loaded / e.total) * 100))
        })
      }

      xhr.onload = () => {
        const ct = xhr.getResponseHeader('content-type') || ''
        let data = null
        if (ct.includes('application/json')) {
          try { data = JSON.parse(xhr.responseText) } catch { /* ignore */ }
        }
        if (xhr.status >= 200 && xhr.status < 300) {
          resolve(data)
        } else {
          const msg = Array.isArray(data?.detail)
            ? data.detail.map(e => `${e.loc?.slice(-1)[0] ?? ''}: ${e.msg}`).join(' | ')
            : data?.message || data?.detail || `Error ${xhr.status}`
          reject(new Error(msg))
        }
      }

      xhr.onerror = () => reject(new Error('Error de red durante la subida'))
      xhr.onabort = () => reject(new Error('Subida cancelada'))
      xhr.send(formData)
    })
  }

  extractDomainZip(domainId, path, dest = '') {
    return this.post(`/api/file-manager/domains/${domainId}/extract`, { path, dest })
  }

  chmodDomainEntry(domainId, path, mode) {
    return this.post(`/api/file-manager/domains/${domainId}/chmod`, { path, mode })
  }

  /**
   * Mueve elementos. `destDomainId` permite mover a OTRO dominio del mismo
   * propietario; null/omitido = misma carpeta del dominio de origen.
   */
  moveDomainEntries(domainId, paths, dest = '', overwrite = false, destDomainId = null) {
    return this.post(`/api/file-manager/domains/${domainId}/move`, {
      paths, dest, overwrite, dest_domain_id: destDomainId,
    })
  }

  copyDomainEntries(domainId, paths, dest = '', overwrite = false, destDomainId = null) {
    return this.post(`/api/file-manager/domains/${domainId}/copy`, {
      paths, dest, overwrite, dest_domain_id: destDomainId,
    })
  }

  compressDomainEntries(domainId, paths, name, dest = '') {
    return this.post(`/api/file-manager/domains/${domainId}/compress`, { paths, dest, name })
  }

  async downloadDomainFile(domainId, path) {
    const response = await fetch(
      `/api/file-manager/domains/${domainId}/download?path=${encodeURIComponent(path)}`,
      { headers: this.getHeaders() }
    )
    if (!response.ok) {
      throw new Error(`Error ${response.status}`)
    }
    return response.blob()
  }

  // PHP versions (available/running — used in domain PHP selector)
  getPHPVersions() {
    return this.get('/api/php/versions')
  }

  // PHP management (admin) — install/enable/disable/uninstall
  getPHPVersionsStatus() {
    return this.get('/api/php/versions/status')
  }

  installPHPVersion(version) {
    return this.post(`/api/php/versions/${version}/install`, {})
  }

  enablePHPVersion(version) {
    return this.post(`/api/php/versions/${version}/enable`, {})
  }

  disablePHPVersion(version) {
    return this.post(`/api/php/versions/${version}/disable`, {})
  }

  uninstallPHPVersion(version) {
    return this.delete(`/api/php/versions/${version}`)
  }

  // Extensiones PHP por versión (admin)
  listPHPExtensions(version) {
    return this.get(`/api/php/versions/${version}/extensions`)
  }
  installPHPExtension(version, ext) {
    return this.post(`/api/php/versions/${version}/extensions/${ext}`, {})
  }
  removePHPExtension(version, ext) {
    return this.delete(`/api/php/versions/${version}/extensions/${ext}`)
  }

  // Límites globales del php.ini de FPM por versión (admin)
  getPHPGlobalLimits(version) {
    return this.get(`/api/php/versions/${version}/limits`)
  }
  setPHPGlobalLimits(version, limits) {
    return this.put(`/api/php/versions/${version}/limits`, { limits })
  }

  changePHPVersion(domainId, phpVersion) {
    return this.put(`/api/domains/${domainId}/php`, {
      php_version: phpVersion
    })
  }

  // SSL
  createSSL(domainId, sslData) {
    return this.post(`/api/domains/${domainId}/ssl`, sslData)
  }

  getSSL(domainId) {
    return this.get(`/api/domains/${domainId}/ssl`)
  }

  deleteSSL(domainId) {
    return this.delete(`/api/domains/${domainId}/ssl`)
  }

  // IPv6
  assignIPv6(domainId, ipv6Data) {
    return this.post(`/api/domains/${domainId}/ipv6`, ipv6Data)
  }

  getIPv6(domainId) {
    return this.get(`/api/domains/${domainId}/ipv6`)
  }

  deleteIPv6(domainId) {
    return this.delete(`/api/domains/${domainId}/ipv6`)
  }

  // DNS
  getDnsZones() {
    return this.get('/api/dns')
  }

  createDnsZone(data) {
    return this.post('/api/dns', data)
  }

  getDnsZone(zoneId) {
    return this.get(`/api/dns/${zoneId}`)
  }

  updateDnsZone(zoneId, data) {
    return this.put(`/api/dns/${zoneId}`, data)
  }

  deleteDnsZone(zoneId) {
    return this.delete(`/api/dns/${zoneId}`)
  }

  regenerateDnsZone(zoneId) {
    return this.post(`/api/dns/${zoneId}/regenerate`, {})
  }

  getDnsRecords(zoneId) {
    return this.get(`/api/dns/${zoneId}/records`)
  }

  addDnsRecord(zoneId, data) {
    return this.post(`/api/dns/${zoneId}/records`, data)
  }

  updateDnsRecord(zoneId, recordId, data) {
    return this.put(`/api/dns/${zoneId}/records/${recordId}`, data)
  }

  deleteDnsRecord(zoneId, recordId) {
    return this.delete(`/api/dns/${zoneId}/records/${recordId}`)
  }

  // DNS Cluster (master/slave)
  getDnsClusterStatus() {
    return this.get('/api/dns/cluster/status')
  }

  getDnsClusterNodes() {
    return this.get('/api/dns/cluster/nodes')
  }

  addDnsClusterNode(data) {
    return this.post('/api/dns/cluster/nodes', data)
  }

  testDnsClusterNode(nodeId) {
    return this.post(`/api/dns/cluster/nodes/${nodeId}/test`, {})
  }

  deleteDnsClusterNode(nodeId) {
    return this.delete(`/api/dns/cluster/nodes/${nodeId}`)
  }

  provisionDnsCluster() {
    return this.post('/api/dns/cluster/provision', {})
  }

  resyncDnsCluster() {
    return this.post('/api/dns/cluster/resync', {})
  }

  getDnsClusterHealth(live = false) {
    return this.get(`/api/dns/cluster/health${live ? '?live=1' : ''}`)
  }

  getDnsNameservers() {
    return this.get('/api/dns/nameservers')
  }

  regenerateAllZones() {
    return this.post('/api/dns/regenerate-all', {})
  }

  getDnssec(zoneId) {
    return this.get(`/api/dns/${zoneId}/dnssec`)
  }

  setDnssec(zoneId, enabled) {
    return this.post(`/api/dns/${zoneId}/dnssec?enabled=${enabled ? 'true' : 'false'}`, {})
  }

  // Settings
  getSettings() {
    return this.get('/api/settings')
  }

  updateSettings(data) {
    return this.put('/api/settings', data)
  }

  issuePanelSSL(data) {
    return this.post('/api/settings/issue-ssl', data)
  }

  revokePanelSSL() {
    return this.post('/api/settings/revoke-ssl', {})
  }

  async getNextIPv6(exclude = null, count = 1) {
    const params = new URLSearchParams()
    if (exclude) params.set('exclude', exclude)
    if (count > 1) params.set('count', count)
    const qs = params.toString() ? '?' + params.toString() : ''
    const data = await this.request(`/api/settings/next-ipv6${qs}`, { method: 'GET', silent: true })
    if (data?.not_configured) return { notConfigured: true }
    return data
  }

  assignPanelIpv6() {
    return this.post('/api/settings/assign-panel-ipv6', {})
  }

  // System
  getSystemStats() {
    return this.get('/api/system/stats')
  }

  getSystemServices() {
    return this.get('/api/system/services')
  }

  controlService(serviceName, action) {
    return this.post(`/api/system/services/${serviceName}/${action}`, {})
  }

  getServiceConfigs(serviceName) {
    return this.get(`/api/system/services/${serviceName}/configs`)
  }

  readServiceConfig(serviceName, fileLabel) {
    return this.get(`/api/system/services/${serviceName}/config/${encodeURIComponent(fileLabel)}`)
  }

  writeServiceConfig(serviceName, fileLabel, content) {
    return this.put(`/api/system/services/${serviceName}/config/${encodeURIComponent(fileLabel)}`, { content })
  }

  // Mail — dominios de correo
  getMailDomains() {
    return this.get('/api/mail/domains')
  }
  getMailGreylist(domainId) {
    return this.get(`/api/mail/domains/${domainId}/greylist`)
  }
  setMailGreylist(domainId, enabled) {
    return this.post(`/api/mail/domains/${domainId}/greylist?enabled=${enabled ? 'true' : 'false'}`, {})
  }
  getMailRouting(domainId) {
    return this.get(`/api/mail/domains/${domainId}/routing`)
  }
  setMailRouting(domainId, mode) {
    return this.put(`/api/mail/domains/${domainId}/routing`, { mode })
  }
  getMailRoutingStatus(domainId) {
    return this.get(`/api/mail/domains/${domainId}/routing/status`)
  }
  getGlobalGreylisting() {
    return this.get('/api/mail/greylisting')
  }
  setGlobalGreylisting(enabled) {
    return this.put(`/api/mail/greylisting?enabled=${enabled ? 'true' : 'false'}`, {})
  }
  getMailSpamToJunk(domainId) {
    return this.get(`/api/mail/domains/${domainId}/spam-to-junk`)
  }
  setMailSpamToJunk(domainId, enabled) {
    return this.post(`/api/mail/domains/${domainId}/spam-to-junk?enabled=${enabled ? 'true' : 'false'}`, {})
  }
  getGlobalSpamToJunk() {
    return this.get('/api/mail/spam-to-junk')
  }
  setGlobalSpamToJunk(enabled) {
    return this.put(`/api/mail/spam-to-junk?enabled=${enabled ? 'true' : 'false'}`, {})
  }
  getServerDeliverability() {
    return this.get('/api/mail/server-deliverability')
  }
  generateServerDkim() {
    return this.post('/api/mail/server-deliverability/generate-dkim', {})
  }
  mailMonitor({ date, domain, search } = {}) {
    const p = new URLSearchParams()
    if (date) p.set('date', date)
    if (domain) p.set('domain', domain)
    if (search) p.set('search', search)
    const qs = p.toString()
    return this.get('/api/mail/monitor' + (qs ? '?' + qs : ''))
  }

  mailAccountAlerts() {
    return this.get('/api/mail/account-alerts')
  }

  createMailDomain(data) {
    return this.post('/api/mail/domains', data)
  }

  getMailDomain(domainId) {
    return this.get(`/api/mail/domains/${domainId}`)
  }

  updateMailDomain(domainId, data) {
    return this.put(`/api/mail/domains/${domainId}`, data)
  }

  deleteMailDomain(domainId) {
    return this.delete(`/api/mail/domains/${domainId}`)
  }

  // Mail — Webmail por dominio
  getWebmailStatus(domainId) {
    return this.get(`/api/mail/domains/${domainId}/webmail`)
  }

  setWebmail(domainId, enabled) {
    return this.post(`/api/mail/domains/${domainId}/webmail?enabled=${enabled ? 'true' : 'false'}`, {})
  }

  issueWebmailSsl(domainId) {
    return this.post(`/api/mail/domains/${domainId}/webmail/ssl`, {})
  }

  getWebmailSslProgress(domainId) {
    return this.get(`/api/mail/domains/${domainId}/webmail/ssl`)
  }

  // Mail — SMTP relay
  getGlobalRelay() {
    return this.get('/api/settings/relay')
  }

  setGlobalRelay(data) {
    return this.post('/api/settings/relay', data)
  }

  getDomainRelay(domainId) {
    return this.get(`/api/mail/domains/${domainId}/relay`)
  }

  setDomainRelay(domainId, data) {
    return this.post(`/api/mail/domains/${domainId}/relay`, data)
  }

  getMailTls(domainId) {
    return this.get(`/api/mail/domains/${domainId}/tls`)
  }

  setMailTls(domainId, enabled) {
    return this.post(`/api/mail/domains/${domainId}/tls?enabled=${enabled ? 'true' : 'false'}`, {})
  }

  getMailAntivirus(domainId) {
    return this.get(`/api/mail/domains/${domainId}/antivirus`)
  }
  setMailAntivirus(domainId, enabled) {
    return this.post(`/api/mail/domains/${domainId}/antivirus?enabled=${enabled ? 'true' : 'false'}`, {})
  }
  // Antivirus — estado global del servidor, firmas y modo milter
  getAntivirusStatus() {
    return this.get(`/api/mail/antivirus/status`)
  }
  updateAntivirusSignatures() {
    return this.post(`/api/mail/antivirus/update-signatures`, {})
  }
  setAntivirusMilter(enabled) {
    return this.post(`/api/mail/antivirus/milter?enabled=${enabled ? 'true' : 'false'}`, {})
  }

  // Git deploy por dominio
  getGitStatus(domainId) {
    return this.get(`/api/git/domains/${domainId}`)
  }

  setupGit(domainId, data) {
    return this.post(`/api/git/domains/${domainId}/setup`, data)
  }

  updateGit(domainId, data) {
    return this.put(`/api/git/domains/${domainId}`, data)
  }

  deployGit(domainId) {
    return this.post(`/api/git/domains/${domainId}/deploy`, {})
  }

  rollbackGit(domainId, releaseName) {
    return this.post(`/api/git/domains/${domainId}/rollback`, { release_name: releaseName })
  }

  getGitDeployments(domainId) {
    return this.get(`/api/git/domains/${domainId}/deployments`)
  }

  genGitDeployKey(domainId) {
    return this.post(`/api/git/domains/${domainId}/deploy-key`, {})
  }

  disableGit(domainId) {
    return this.delete(`/api/git/domains/${domainId}`)
  }

  // Mail — DKIM
  generateDkim(domainId, selector = 'mail') {
    return this.post(`/api/mail/domains/${domainId}/dkim`, { selector })
  }

  getDkimInfo(domainId) {
    return this.get(`/api/mail/domains/${domainId}/dkim`)
  }

  deleteDkim(domainId) {
    return this.delete(`/api/mail/domains/${domainId}/dkim`)
  }

  // Mail — buzones
  getMailboxes(domainId) {
    return this.get(`/api/mail/domains/${domainId}/mailboxes`)
  }

  getMailSendUsage(domainId) {
    return this.get(`/api/mail/domains/${domainId}/send-usage`)
  }

  createMailbox(domainId, data) {
    return this.post(`/api/mail/domains/${domainId}/mailboxes`, data)
  }

  updateMailbox(domainId, mailboxId, data) {
    return this.put(`/api/mail/domains/${domainId}/mailboxes/${mailboxId}`, data)
  }

  deleteMailbox(domainId, mailboxId) {
    return this.delete(`/api/mail/domains/${domainId}/mailboxes/${mailboxId}`)
  }

  // Mail — alias
  getMailAliases(domainId) {
    return this.get(`/api/mail/domains/${domainId}/aliases`)
  }

  createMailAlias(domainId, data) {
    return this.post(`/api/mail/domains/${domainId}/aliases`, data)
  }

  deleteMailAlias(domainId, aliasId) {
    return this.delete(`/api/mail/domains/${domainId}/aliases/${aliasId}`)
  }

  // Roundcube Webmail — autologin
  /**
   * Consulta si Roundcube está instalado y devuelve su URL.
   * @returns {{ enabled: boolean, url: string|null }}
   */
  getRoundcubeStatus() {
    return this.get('/api/mail/roundcube/status')
  }

  /**
   * Genera un token de autologin de un solo uso (TTL 60s) para el buzón dado.
   * El resultado incluye la URL completa con el token lista para abrir en nueva pestaña.
   * @param {number} domainId
   * @param {number} mailboxId
   * @returns {{ token: string, url: string, expires_in: number }}
   */
  getWebmailToken(domainId, mailboxId) {
    return this.post(
      `/api/mail/domains/${domainId}/mailboxes/${mailboxId}/webmail-token`,
      {}
    )
  }

  // ─── Seguridad (Fase 12) ────────────────────────────────────────────────

  // Firewall
  getFirewallStatus() { return this.get('/api/firewall/status') }
  getFirewallSystemPorts() { return this.get('/api/firewall/system-ports') }
  toggleSystemPort(proto, port, open, confirm = null) {
    return this.post(`/api/firewall/system-ports/${proto}/${port}`, { open, confirm })
  }
  getFirewallRules(onlyActive = false) {
    return this.get(`/api/firewall/rules${onlyActive ? '?only_active=true' : ''}`)
  }
  createFirewallRule(data)        { return this.post('/api/firewall/rules', data) }
  updateFirewallRule(id, data)    { return this.put(`/api/firewall/rules/${id}`, data) }
  deleteFirewallRule(id)          { return this.delete(`/api/firewall/rules/${id}`) }
  applyFirewallRules()            { return this.post('/api/firewall/apply', {}) }

  // Fail2ban
  getFail2banStatus()             { return this.get('/api/fail2ban/status') }
  getFail2banJails()              { return this.get('/api/fail2ban/jails') }
  toggleFail2banJail(jail, enabled) {
    return this.post(`/api/fail2ban/jails/${jail}/toggle?enabled=${enabled}`, {})
  }
  getBannedIps()                  { return this.get('/api/fail2ban/banned') }
  unbanIp(ip, jail = null)        { return this.post('/api/fail2ban/unban', { ip, jail }) }
  manualBanIp(data)               { return this.post('/api/fail2ban/ban', data) }
  getFail2banWhitelist()          { return this.get('/api/fail2ban/whitelist') }
  addFail2banWhitelist(ip)        { return this.post('/api/fail2ban/whitelist', { ip }) }
  removeFail2banWhitelist(ip)     {
    return this.delete(`/api/fail2ban/whitelist/${encodeURIComponent(ip)}`)
  }

  // IP Lists
  getIpLists()                    { return this.get('/api/firewall/ip-lists') }
  createIpList(data)              { return this.post('/api/firewall/ip-lists', data) }
  updateIpList(id, data)          { return this.put(`/api/firewall/ip-lists/${id}`, data) }
  deleteIpList(id)                { return this.delete(`/api/firewall/ip-lists/${id}`) }
  refreshIpList(id)               { return this.post(`/api/firewall/ip-lists/${id}/refresh`, {}) }
  previewIpList(id, limit = 50)   {
    return this.get(`/api/firewall/ip-lists/${id}/preview?limit=${limit}`)
  }
  // Bloqueo por país (geo-blocking)
  getGeoCatalog()                 { return this.get('/api/firewall/geo/catalog') }
  geoBlock(cc)                    { return this.post(`/api/firewall/geo/${cc}/block`, {}) }
  geoUnblock(cc)                  { return this.post(`/api/firewall/geo/${cc}/unblock`, {}) }
  getGeoApplyStatus()             { return this.get('/api/firewall/geo/apply-status') }

  // php.ini por dominio
  getDomainPhpConfig(domainId) {
    return this.get(`/api/domains/${domainId}/php-config`)
  }
  setDomainPhpConfig(domainId, overrides) {
    return this.put(`/api/domains/${domainId}/php-config`, { overrides })
  }

  // Tuning de recursos del pool PHP-FPM por dominio
  getDomainFpmConfig(domainId) {
    return this.get(`/api/domains/${domainId}/fpm-config`)
  }
  setDomainFpmConfig(domainId, tuning) {
    // tuning = { preset, manual: { 'pm.max_children': N, ... } }
    return this.put(`/api/domains/${domainId}/fpm-config`, tuning)
  }

  // Redis dedicado por dominio (caché de objetos)
  getDomainRedis(domainId) {
    return this.get(`/api/domains/${domainId}/redis`)
  }
  setDomainRedis(domainId, enabled, maxmemoryMb = 64) {
    return this.put(`/api/domains/${domainId}/redis`, { enabled, maxmemory_mb: maxmemoryMb })
  }

  // Tuner de MariaDB/MySQL (admin)
  getDbTunerStatus() {
    return this.get('/api/db-tuner/status')
  }
  setDbTunerConfig(directives) {
    return this.put('/api/db-tuner/config', { directives })
  }
  restartDbTuner() {
    return this.post('/api/db-tuner/restart', {})
  }

  // FastCGI cache por dominio
  setDomainCache(domainId, enabled, ttlMinutes = 60) {
    return this.put(`/api/domains/${domainId}/cache`, { enabled, ttl_minutes: ttlMinutes })
  }
  purgeDomainCache(domainId) {
    return this.post(`/api/domains/${domainId}/cache/purge`, {})
  }

  // Directivas nginx/apache personalizadas del dominio
  updateDomainCustomConfig(domainId, data) {
    return this.put(`/api/domains/${domainId}/custom-config`, data)
  }

  // Protección con contraseña (auth básica)
  updateDomainHttpauth(domainId, data) {
    return this.put(`/api/domains/${domainId}/httpauth`, data)
  }

  // Estadísticas de visitas (GoAccess) — devuelve el HTML del informe
  async getDomainStats(domainId) {
    const url = `${this.baseURL}/api/domains/${domainId}/stats`
    const resp = await fetch(url, { headers: { 'Authorization': `Bearer ${localStorage.getItem('token') || this.token}` } })
    if (!resp.ok) {
      let msg = `Error ${resp.status}`
      try { const j = await resp.json(); msg = j.detail || j.message || msg } catch { /* */ }
      const err = new Error(msg); err.status = resp.status; throw err
    }
    return await resp.text()
  }

  // Logs y disk por dominio
  getDomainLogs(domainId, type = 'access', lines = 200) {
    return this.get(`/api/domains/${domainId}/logs?type=${type}&lines=${lines}`)
  }
  getDomainDisk(domainId, refresh = false) {
    return this.get(`/api/domains/${domainId}/disk${refresh ? '?refresh=true' : ''}`)
  }
  // Peso del correo de un dominio (cacheado; con refresh=true fuerza el du)
  getMailDomainDisk(mailDomainId, refresh = false) {
    return this.get(`/api/mail/domains/${mailDomainId}/disk${refresh ? '?refresh=true' : ''}`)
  }

  // Autoinstalador de apps (WordPress, …)
  installApp(domainId, data) {
    return this.post(`/api/domains/${domainId}/install-app`, data)
  }

  // Idiomas disponibles para instalar WordPress (es_ES por defecto)
  getWordpressLocales() {
    return this.get(`/api/apps/wordpress/locales`)
  }

  // ── Migración de backups (Hestia) ──
  // Multipart (file UploadFile o path en el servidor). Usamos XHR para no forzar
  // Content-Type (el navegador pone el boundary) y poder reportar progreso de subida.
  _multipart(endpoint, formData, onProgress = null) {
    return new Promise((resolve, reject) => {
      const xhr = new XMLHttpRequest()
      xhr.open('POST', endpoint)
      xhr.setRequestHeader('Authorization', `Bearer ${localStorage.getItem('token') || this.token}`)
      if (onProgress) {
        xhr.upload.addEventListener('progress', (e) => {
          if (e.lengthComputable) onProgress(Math.round((e.loaded / e.total) * 100))
        })
      }
      xhr.onload = () => {
        const ct = xhr.getResponseHeader('content-type') || ''
        let data = null
        if (ct.includes('application/json')) { try { data = JSON.parse(xhr.responseText) } catch { /* */ } }
        if (xhr.status >= 200 && xhr.status < 300) resolve(data)
        else {
          let msg
          if (Array.isArray(data?.detail)) msg = data.detail.map(e => `${e.loc?.slice(-1)[0] ?? ''}: ${e.msg}`).join(' | ')
          else if (data?.detail && typeof data.detail === 'object') msg = data.detail.message || JSON.stringify(data.detail)
          else msg = data?.message || data?.detail || `Error ${xhr.status}`
          const err = new Error(msg); err.status = xhr.status; err.data = data?.detail
          reject(err)
        }
      }
      xhr.onerror = () => reject(new Error('Error de red'))
      xhr.send(formData)
    })
  }
  migrationAnalyze(formData, onProgress = null) {
    return this._multipart('/api/migrations/analyze', formData, onProgress)
  }
  migrationImport(formData, onProgress = null) {
    return this._multipart('/api/migrations/import', formData, onProgress)
  }
  getMigrationJob(jobId) {
    return this.get(`/api/migrations/jobs/${jobId}`)
  }

  getActiveMigrationJobs() {
    return this.get('/api/migrations/jobs')
  }

  // ── Detección y gestión de app instalada (WP Toolkit) ──
  getDomainApp(domainId)         { return this.get(`/api/domains/${domainId}/app`) }
  getWpInfo(domainId, updates = false) {
    return this.get(`/api/domains/${domainId}/wp/info${updates ? '?updates=1' : ''}`)
  }
  getWpUpdates(domainId)         { return this.get(`/api/domains/${domainId}/wp/updates`) }
  getWpItems(domainId, kind)     { return this.get(`/api/domains/${domainId}/wp/${kind}s`) }
  wpAction(domainId, action, data = {}) {
    return this.post(`/api/domains/${domainId}/wp/${action}`, data)
  }
  wpCli(domainId, command) {
    return this.post(`/api/domains/${domainId}/wp/cli`, { command })
  }
  wpCliHistory(domainId, limit = 30) {
    return this.get(`/api/domains/${domainId}/wp/cli-history?limit=${limit}`)
  }
  getWpStaging(domainId) { return this.get(`/api/domains/${domainId}/wp/staging`) }
  wpStagingOp(domainId, op) {
    return this.post(`/api/domains/${domainId}/wp/staging/${op}`, {})
  }
  getWpSafeUpdate(domainId) { return this.get(`/api/domains/${domainId}/wp/safe-update`) }
  wpSafeUpdateRun(domainId) { return this.post(`/api/domains/${domainId}/wp/safe-update`, {}) }
  wpSafeUpdateAuto(domainId, enable) {
    return this.post(`/api/domains/${domainId}/wp/safe-update/auto`, { enable })
  }

  // ── Aplicación (dominio con proceso propio tras nginx) ──
  getApplication(domainId)          { return this.get(`/api/domains/${domainId}/application`) }
  saveApplication(domainId, cfg)    { return this.put(`/api/domains/${domainId}/application`, cfg) }
  applicationOp(domainId, op)       { return this.post(`/api/domains/${domainId}/application/${op}`, {}) }
  getApplicationLog(domainId, lines = 200, process = '') {
    return this.get(`/api/domains/${domainId}/application/log?lines=${lines}` + (process ? `&process=${encodeURIComponent(process)}` : ''))
  }
  getApplicationEnv(domainId)       { return this.get(`/api/domains/${domainId}/application/env`) }
  saveApplicationEnv(domainId, content, restart = false) {
    return this.put(`/api/domains/${domainId}/application/env`, { content, restart })
  }

  // ── Laravel (pestaña Laravel del dominio) ──
  getLaravelInfo(domainId)         { return this.get(`/api/domains/${domainId}/laravel/info`) }
  laravelFix(domainId, check)      { return this.post(`/api/domains/${domainId}/laravel/fix/${check}`, {}) }
  laravelAction(domainId, action)  { return this.post(`/api/domains/${domainId}/laravel/action/${action}`, {}) }
  laravelArtisan(domainId, command) { return this.post(`/api/domains/${domainId}/laravel/artisan`, { command }) }
  laravelArtisanHistory(domainId)  { return this.get(`/api/domains/${domainId}/laravel/artisan-history`) }
  getLaravelEnv(domainId)          { return this.get(`/api/domains/${domainId}/laravel/env`) }
  saveLaravelEnv(domainId, content) { return this.put(`/api/domains/${domainId}/laravel/env`, { content }) }
  getLaravelLogs(domainId, file = '', lines = 300) {
    const q = new URLSearchParams({ lines: String(lines) })
    if (file) q.set('file', file)
    return this.get(`/api/domains/${domainId}/laravel/logs?${q}`)
  }
  clearLaravelLog(domainId, file)  { return this.post(`/api/domains/${domainId}/laravel/logs/clear`, { file }) }
  getLaravelWorkers(domainId)      { return this.get(`/api/domains/${domainId}/laravel/workers`) }
  saveLaravelWorkers(domainId, cfg) { return this.put(`/api/domains/${domainId}/laravel/workers`, cfg) }
  laravelWorkersOp(domainId, op)   { return this.post(`/api/domains/${domainId}/laravel/workers/${op}`, {}) }
  getLaravelWorkersLog(domainId, lines = 200) { return this.get(`/api/domains/${domainId}/laravel/workers-log?lines=${lines}`) }
  laravelCron(domainId, kind, enable) { return this.post(`/api/domains/${domainId}/laravel/cron/${kind}`, { enable }) }

  // ── Composer (dependencias PHP del proyecto del dominio) ──
  // dir = carpeta de trabajo relativa a la raíz del dominio (public_html, private…)
  getComposerLocations(domainId) { return this.get(`/api/domains/${domainId}/composer/locations`) }
  getComposerStatus(domainId, dir = '') {
    return this.get(`/api/domains/${domainId}/composer/status` + (dir ? `?dir=${encodeURIComponent(dir)}` : ''))
  }
  getComposerPackages(domainId, dir = '') {
    return this.get(`/api/domains/${domainId}/composer/packages` + (dir ? `?dir=${encodeURIComponent(dir)}` : ''))
  }
  composerAction(domainId, action, data = {}, dir = '') {
    return this.post(`/api/domains/${domainId}/composer/${action}`, dir ? { ...data, dir } : data)
  }

  // SFTP
  getSftpStatus(userId)           { return this.get(`/api/users/${userId}/sftp`) }
  setSftpEnabled(userId, enabled) {
    return this.post(`/api/users/${userId}/sftp/enable`, { enabled })
  }
  setSftpPassword(userId, password) {
    return this.put(`/api/users/${userId}/sftp/password`, { password })
  }
  addSftpKey(userId, publicKey) {
    return this.post(`/api/users/${userId}/sftp/keys`, { public_key: publicKey })
  }
  removeSftpKey(userId, fingerprint) {
    return this.delete(`/api/users/${userId}/sftp/keys/${encodeURIComponent(fingerprint)}`)
  }
  // SFTP subcuentas
  getSftpFolders(userId)          { return this.get(`/api/users/${userId}/sftp/folders`) }
  getSftpAccounts(userId)         { return this.get(`/api/users/${userId}/sftp/accounts`) }
  createSftpAccount(userId, data) { return this.post(`/api/users/${userId}/sftp/accounts`, data) }
  deleteSftpAccount(userId, accId) {
    return this.delete(`/api/users/${userId}/sftp/accounts/${accId}`)
  }
  setSftpAccountTarget(userId, accId, targetSubpath) {
    return this.put(`/api/users/${userId}/sftp/accounts/${accId}/target`, { target_subpath: targetSubpath })
  }
  setSftpAccountReadOnly(userId, accId, readOnly) {
    return this.put(`/api/users/${userId}/sftp/accounts/${accId}/read-only`, { read_only: !!readOnly })
  }
  setSftpAccountPassword(userId, accId, password) {
    return this.put(`/api/users/${userId}/sftp/accounts/${accId}/password`, { password })
  }
  addSftpAccountKey(userId, accId, publicKey) {
    return this.post(`/api/users/${userId}/sftp/accounts/${accId}/keys`, { public_key: publicKey })
  }
  removeSftpAccountKey(userId, accId, fingerprint) {
    return this.delete(`/api/users/${userId}/sftp/accounts/${accId}/keys/${encodeURIComponent(fingerprint)}`)
  }

  // Plans
  getPlans()                      { return this.get('/api/plans') }
  getPlan(id)                     { return this.get(`/api/plans/${id}`) }
  createPlan(data)                { return this.post('/api/plans', data) }
  updatePlan(id, data)            { return this.put(`/api/plans/${id}`, data) }
  deletePlan(id)                  { return this.delete(`/api/plans/${id}`) }
  assignPlanToUser(userId, planId) {
    return this.post(`/api/users/${userId}/assign-plan/${planId}`, {})
  }
  unassignPlanFromUser(userId)    {
    return this.post(`/api/users/${userId}/unassign-plan`, {})
  }

  // CrowdSec
  getCrowdsecStatus()             { return this.get('/api/crowdsec/status') }
  getCrowdsecCapi()               { return this.get('/api/crowdsec/capi') }
  getCrowdsecDecisions()          { return this.get('/api/crowdsec/decisions') }
  addCrowdsecDecision(data)       { return this.post('/api/crowdsec/decisions', data) }
  deleteCrowdsecDecisionById(id)  { return this.delete(`/api/crowdsec/decisions/by-id/${id}`) }
  deleteCrowdsecDecisionByIp(ip)  {
    return this.delete(`/api/crowdsec/decisions/by-ip/${encodeURIComponent(ip)}`)
  }
  getCrowdsecAlerts(limit = 50)   { return this.get(`/api/crowdsec/alerts?limit=${limit}`) }
  getCrowdsecBouncers()           { return this.get('/api/crowdsec/bouncers') }
  getCrowdsecCollections()        { return this.get('/api/crowdsec/collections') }
  getCrowdsecScenarios()          { return this.get('/api/crowdsec/scenarios') }
  getCrowdsecMetrics()            { return this.get('/api/crowdsec/metrics') }

  // Security monitor
  getSecurityAudit(category = null, limit = 100) {
    let url = `/api/security/audit?limit=${limit}`
    if (category) url += `&category=${encodeURIComponent(category)}`
    return this.get(url)
  }
  getActiveConnections(listening = false) {
    return this.get(`/api/security/connections${listening ? '?listening=true' : ''}`)
  }

  // Aislamiento PHP (open_basedir / pool FPM por dominio)
  auditPhpIsolation() {
    return this.get('/api/security/php-isolation')
  }
  repairPhpIsolation() {
    return this.post('/api/security/php-isolation/repair', {})
  }

  // Health check
  health() {
    return this.get('/api/health')
  }

  // Authentication
  login(credentials) {
    return this.request('/api/auth/login', {
      method: 'POST',
      body: JSON.stringify(credentials),
      skipAuthRedirect: true
    })
  }

  // ── Renovación de sesión ────────────────────────────────────────────────
  // El JWT dura 24 h y antes no se renovaba: al cumplirse, la sesión moría a
  // mitad de trabajo. Ahora se re-emite periódicamente mientras la pestaña
  // está abierta, de modo que quien usa el panel a diario no vuelve a ver el
  // login de golpe.

  /** Devuelve los segundos que le quedan al token actual (0 si no vale). */
  tokenSecondsLeft() {
    const t = localStorage.getItem('token') || this.token
    if (!t) return 0
    try {
      // El payload va en base64url: hay que normalizarlo antes de atob().
      const b64 = t.split('.')[1].replace(/-/g, '+').replace(/_/g, '/')
      const { exp } = JSON.parse(atob(b64))
      if (!exp) return 0
      return Math.max(0, exp - Math.floor(Date.now() / 1000))
    } catch (e) {
      return 0   // token ilegible: que lo trate el 401 de siempre
    }
  }

  async refreshToken() {
    // skipAuthRedirect: si el token ya caducó, este 401 NO debe expulsar al
    // login por su cuenta — deja que lo haga la petición real del usuario.
    const r = await this.request('/api/auth/refresh', {
      method: 'POST', skipAuthRedirect: true, silent: true,
    })
    if (r?.access_token) {
      localStorage.setItem('token', r.access_token)
      this.token = r.access_token
    }
    return r
  }

  /**
   * Arranca la renovación automática. Comprueba cada 5 min y renueva cuando al
   * token le queda menos de 1 h. No renueva si no hay sesión, y si falla lo
   * ignora: el token viejo sigue siendo válido hasta su expiración real.
   */
  startSessionRenewal() {
    if (this._renewTimer) return          // idempotente: no duplicar timers
    const RENEW_BELOW = 3600              // renovar con < 1 h de margen
    const CHECK_EVERY = 5 * 60 * 1000     // mirar cada 5 min
    const tick = async () => {
      const left = this.tokenSecondsLeft()
      if (left > 0 && left < RENEW_BELOW) {
        try { await this.refreshToken() } catch (e) { /* reintenta al siguiente tick */ }
      }
    }
    this._renewTimer = setInterval(tick, CHECK_EVERY)
    // Al volver a la pestaña: si estuvo horas en segundo plano, los timers del
    // navegador se ralentizan y puede haberse pasado la ventana de renovación.
    this._onVisible = () => { if (!document.hidden) tick() }
    document.addEventListener('visibilitychange', this._onVisible)
    tick()
  }

  stopSessionRenewal() {
    if (this._renewTimer) { clearInterval(this._renewTimer); this._renewTimer = null }
    if (this._onVisible) {
      document.removeEventListener('visibilitychange', this._onVisible)
      this._onVisible = null
    }
  }

  logout() {
    return this.post('/api/auth/logout', {})
  }

  getCurrentUser() {
    return this.get('/api/auth/me')
  }

  changePassword(data) {
    return this.post('/api/auth/change-password', data)
  }

  // 2FA
  get2FAStatus() {
    return this.get('/api/auth/2fa/status')
  }

  setup2FA() {
    return this.get('/api/auth/2fa/setup')
  }

  enable2FA(code) {
    return this.post('/api/auth/2fa/enable', { code })
  }

  disable2FA(code) {
    return this.post('/api/auth/2fa/disable', { code })
  }

  verify2FA(tempToken, code) {
    return this.request('/api/auth/2fa/verify', {
      method: 'POST',
      body: JSON.stringify({ temp_token: tempToken, code }),
      skipAuthRedirect: true
    })
  }

  // Cron jobs
  getCrons(userId = null) {
    return this.get(userId ? `/api/crons?user_id=${userId}` : '/api/crons')
  }

  createCron(data) {
    return this.post('/api/crons', data)
  }

  updateCron(cronId, data) {
    return this.put(`/api/crons/${cronId}`, data)
  }

  deleteCron(cronId) {
    return this.delete(`/api/crons/${cronId}`)
  }

  toggleCron(cronId) {
    return this.post(`/api/crons/${cronId}/toggle`)
  }
  runCron(cronId) {
    return this.post(`/api/crons/${cronId}/run`)
  }
  cronRuns(cronId) {
    return this.get(`/api/crons/${cronId}/runs`)
  }
  cronLastRuns() {
    return this.get('/api/crons/last-runs')
  }
  // Asistente de crons
  cronAssistantDomains() {
    return this.get('/api/crons/assistant/domains')
  }
  cronAssistantBrowse(domainId, path = '') {
    return this.get(`/api/crons/assistant/browse?domain_id=${domainId}&path=${encodeURIComponent(path)}`)
  }
  cronAssistantBuild(data) {
    return this.post('/api/crons/assistant/build', data)
  }
  cronNextRuns(schedule) {
    return this.post('/api/crons/assistant/next-runs', schedule)
  }
  testCron(command, userId = null) {
    return this.post('/api/crons/test', { command, user_id: userId })
  }

  // Backups
  getBackupJobs() {
    return this.get('/api/backups')
  }

  getBackupJob(jobId) {
    return this.get(`/api/backups/${jobId}`)
  }

  createBackupJob(data) {
    return this.post('/api/backups', data)
  }

  updateBackupJob(jobId, data) {
    return this.put(`/api/backups/${jobId}`, data)
  }

  deleteBackupJob(jobId) {
    return this.delete(`/api/backups/${jobId}`)
  }

  runBackupJob(jobId, forceFull = false) {
    return this.post(`/api/backups/${jobId}/run`, { force_full: forceFull })
  }

  getBackupRecords(jobId) {
    return this.get(`/api/backups/${jobId}/records`)
  }

  getBackupActivity() {
    return this.get(`/api/backups/recent-activity`)
  }

  // ── Licencia del panel ──
  getLicenseStatus(refresh = false) {
    return this.get(`/api/license/status${refresh ? '?refresh=true' : ''}`)
  }

  activateLicense(key) {
    return this.post('/api/license/activate', { key })
  }

  getBackupRecord(recordId) {
    return this.get(`/api/backups/records/${recordId}`)
  }

  testBackupSftp(jobId) {
    return this.post(`/api/backups/${jobId}/test-sftp`, {})
  }
  testBackupS3(jobId) {
    return this.post(`/api/backups/${jobId}/test-s3`, {})
  }

  // Terminal web (ttyd)
  getTerminalStatus() {
    return this.get(`/api/terminal/status`)
  }
  installTerminal() {
    return this.post(`/api/terminal/install`, {})
  }
  uninstallTerminal() {
    return this.post(`/api/terminal/uninstall`, {})
  }
  openTerminalSession(target) {
    return this.post(`/api/terminal/session`, target ? { target } : {})
  }

  getBackupSnapshots(jobId, domain = null) {
    const q = domain ? `?domain=${encodeURIComponent(domain)}` : ''
    return this.get(`/api/backups/${jobId}/snapshots${q}`)
  }

  getBackupJobDomains(jobId) {
    return this.get(`/api/backups/${jobId}/domains`)
  }

  getSnapshotContents(jobId, snapshotId, domain = null) {
    const q = domain ? `?domain=${encodeURIComponent(domain)}` : ''
    return this.get(`/api/backups/${jobId}/snapshots/${snapshotId}/contents${q}`)
  }

  restoreBackup(jobId, data) {
    return this.post(`/api/backups/${jobId}/restore`, data)
  }

  // ─── Plantillas web (Fase 15) ───────────────────────────────────────────

  getTemplates() {
    return this.get('/api/templates')
  }

  getTemplate(id) {
    return this.get(`/api/templates/${id}`)
  }

  createTemplate(data) {
    return this.post('/api/templates', data)
  }

  updateTemplate(id, data) {
    return this.put(`/api/templates/${id}`, data)
  }

  deleteTemplate(id) {
    return this.delete(`/api/templates/${id}`)
  }

  applyTemplate(domainId, templateId, options = {}) {
    return this.post(`/api/domains/${domainId}/apply-template`, {
      template_id:  templateId,
      enable_cache: options.enable_cache ?? null,
      ttl_minutes:  options.ttl_minutes  ?? 60,
    })
  }

  // ─── IPs del servidor (Fase 16) ─────────────────────────────────────────

  getServerIps() {
    return this.get('/api/server-ips/available')
  }

  // ── SSL por dominio ──────────────────────────────────────────────────────
  getDomainSSL(domainId) {
    return this.get(`/api/domains/${domainId}/ssl`)
  }

  toggleDomainSSL(domainId, data) {
    return this.put(`/api/domains/${domainId}/ssl/toggle`, data)
  }

  startDomainSslIssue(domainId, data) {
    return this.post(`/api/domains/${domainId}/ssl/issue`, data)
  }

  getDomainSslIssue(domainId) {
    return this.get(`/api/domains/${domainId}/ssl/issue`)
  }

  // ── Actualizaciones del sistema ──────────────────────────────────────────
  getSystemUpdates() {
    return this.get('/api/system/updates')
  }

  runSystemUpgrade(packageName) {
    return this.post('/api/system/updates/upgrade', packageName ? { package: packageName } : {})
  }

  repairDpkg() {
    return this.post('/api/system/updates/repair-dpkg', {})
  }
  // Dominios alias (otros nombres que llevan a la web del dominio)
  getDomainAliases(domainId) {
    return this.get(`/api/domains/${domainId}/aliases`)
  }
  addDomainAlias(domainId, aliasName, redirect = true) {
    return this.post(`/api/domains/${domainId}/aliases`, { alias_name: aliasName, redirect })
  }
  updateDomainAlias(domainId, aliasId, redirect) {
    return this.put(`/api/domains/${domainId}/aliases/${aliasId}`, { redirect })
  }
  deleteDomainAlias(domainId, aliasId) {
    return this.delete(`/api/domains/${domainId}/aliases/${aliasId}`)
  }
  retryDomainAliasSsl(domainId) {
    return this.post(`/api/domains/${domainId}/aliases/ssl`, {})
  }
  createDomainAliasDns(domainId, aliasId) {
    return this.post(`/api/domains/${domainId}/aliases/${aliasId}/dns`, {})
  }
  // Consumo de CPU/RAM por dominio (pool PHP-FPM)
  getDomainResources(domainId, range = '24h') {
    return this.get(`/api/domains/${domainId}/resources?range=${range}`)
  }
  getTopResources(range = '24h', limit = 20) {
    return this.get(`/api/resources/top?range=${range}&limit=${limit}`)
  }
  // Certificado SSL propio (subido)
  uploadCustomCert(domainId, data) {
    return this.post(`/api/domains/${domainId}/ssl/custom`, data)
  }
  removeCustomCert(domainId) {
    return this.delete(`/api/domains/${domainId}/ssl/custom`)
  }
  // Acceso por país/IP por dominio
  getDomainAccess(domainId) {
    return this.get(`/api/domains/${domainId}/access`)
  }
  saveDomainAccess(domainId, rules) {
    return this.put(`/api/domains/${domainId}/access`, rules)
  }
  saveDomainHotlink(domainId, data) {
    return this.put(`/api/domains/${domainId}/hotlink`, data)
  }
  // Escaneo de malware
  getDomainMalware(domainId) {
    return this.get(`/api/domains/${domainId}/malware`)
  }
  scanDomainMalware(domainId) {
    return this.post(`/api/domains/${domainId}/malware/scan`, {})
  }
  domainMalwareAction(domainId, findingId, action) {
    return this.post(`/api/domains/${domainId}/malware/${findingId}/${action}`, {})
  }
  getMalwareOverview() {
    return this.get('/api/malware/overview')
  }
  saveMalwareSettings(data) {
    return this.put('/api/malware/settings', data)
  }
  // Estado del trabajo de apt/dpkg en segundo plano (upgrade o repair)
  getUpdatesJob() {
    return this.request('/api/system/updates/job', { method: 'GET', silent: true })
  }

  // Auto-actualización del PANEL (git pull + build + restart)
  checkPanelUpdate() {
    return this.get('/api/system/panel-update')
  }
  applyPanelUpdate() {
    return this.post('/api/system/panel-update', {})
  }
  panelUpdateStatus() {
    return this.get('/api/system/panel-update/status')
  }
  setPanelAutoUpdate(enabled, hour = 4) {
    return this.post(`/api/system/panel-update/auto?enabled=${enabled ? 'true' : 'false'}&hour=${hour}`, {})
  }

  // Componentes gestionados por el panel (Roundcube, ttyd…): los que NO vienen
  // de apt y por tanto solo se pueden actualizar desde aquí.
  getSystemComponents() {
    return this.get('/api/system/components')
  }
  upgradeSystemComponent(key) {
    return this.post(`/api/system/components/${encodeURIComponent(key)}/upgrade`, {})
  }

  // Visor de logs del servidor
  getLogsCatalog() {
    return this.get('/api/system/logs/catalog')
  }
  readSystemLog(key, { lines = 300, search = '', regex = false } = {}) {
    const q = new URLSearchParams({ key, lines, search, regex })
    return this.get(`/api/system/logs?${q.toString()}`)
  }

  getNotifications(onlyUnread = false) {
    return this.get(`/api/notifications?only_unread=${onlyUnread ? 'true' : 'false'}`)
  }

  getUnreadCount() {
    return this.get('/api/notifications/unread-count')
  }

  markNotificationRead(id) {
    return this.post(`/api/notifications/${id}/read`, {})
  }

  markAllNotificationsRead() {
    return this.post('/api/notifications/read-all', {})
  }

  setDomainRateLimit(domainId, enabled, rps, burst) {
    return this.put(`/api/domains/${domainId}/rate-limit`, { enabled, rps, burst })
  }

  setDomainBadBots(domainId, patterns) {
    return this.put(`/api/domains/${domainId}/bad-bots`, { patterns })
  }

  // Estado de protección WP + análisis de ataque de UN dominio (pane Seguridad)
  getDomainWpProtection(domainId) {
    return this.get(`/api/domains/${domainId}/wp-protection`)
  }

  // Protección WordPress anti fuerza bruta (xmlrpc + rate-limit wp-login)
  setDomainWpProtection(domainId, { xmlrpc_blocked, wp_login_ratelimit } = {}) {
    const body = {}
    if (xmlrpc_blocked !== undefined) body.xmlrpc_blocked = xmlrpc_blocked
    if (wp_login_ratelimit !== undefined) body.wp_login_ratelimit = wp_login_ratelimit
    return this.put(`/api/domains/${domainId}/wp-protection`, body)
  }

  // Avisos de ataque WP para el dashboard (dominios bajo ataque sin proteger)
  getWpAttackAlerts() {
    return this.get(`/api/domains/wp-attack-alerts`)
  }

  // Vista admin: TODOS los dominios con su estado de protección WP (tabla gestión)
  getWpProtectionOverview() {
    return this.get(`/api/domains/wp-protection-overview`)
  }

  setDomainPhpHardening(domainId, relaxed) {
    return this.put(`/api/domains/${domainId}/php-hardening`, { relaxed })
  }

  // ─── Usuarios adicionales de BD ──────────────────────────────────────────

  getDbUsers(dbId) {
    return this.get(`/api/databases/${dbId}/users`)
  }

  createDbUser(dbId, data) {
    return this.post(`/api/databases/${dbId}/users`, data)
  }

  updateDbUser(dbId, userId, data) {
    return this.put(`/api/databases/${dbId}/users/${userId}`, data)
  }

  deleteDbUser(dbId, userId) {
    return this.delete(`/api/databases/${dbId}/users/${userId}`)
  }
}

export default new APIClient()
