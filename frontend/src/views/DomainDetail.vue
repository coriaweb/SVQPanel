<template>
  <div class="domain-detail">
    <!-- Cabecera -->
    <header class="dd-head">
      <div class="dd-head__left">
        <router-link to="/domains" class="dd-back" title="Volver a dominios"><i class="bi bi-arrow-left"></i></router-link>
        <div>
          <h1 class="dd-title">
            <i class="bi bi-globe2"></i>
            {{ domain?.domain_name || '—' }}
          </h1>
          <p class="dd-sub" v-if="domain">
            <StatusBadge
              :status="domain.is_suspended ? 'warning' : (domain.is_active ? 'active' : 'error')"
              :label="domain.is_suspended ? 'Suspendido' : (domain.is_active ? 'Activo' : 'Inactivo')" />
            <span class="dd-sub__sep">·</span>
            <span v-if="domain.mail_dns_only"><i class="bi bi-envelope me-1"></i>Solo correo / DNS</span>
            <span v-else class="mono">PHP {{ domain.php_version || '—' }}</span>
          </p>
        </div>
      </div>
      <div class="dd-head__actions" v-if="domain && !domain.mail_dns_only">
        <BaseButton variant="secondary" size="sm" icon="box-arrow-up-right" tag="a"
          v-bind="{ href: 'http://' + domain.domain_name, target: '_blank' }">Visitar</BaseButton>
        <BaseButton variant="secondary" size="sm" icon="folder2-open" @click="goFiles">Archivos</BaseButton>
      </div>
    </header>

    <!-- ===== Aviso de ataque WordPress (visible arriba, en cualquier pestaña) ===== -->
    <div v-if="wpAttack && wpAttack.under_attack" class="dd-attack">
      <div class="dd-attack__icon"><i class="bi bi-exclamation-octagon-fill"></i></div>
      <div class="dd-attack__body">
        <strong>Este sitio WordPress está bajo un ataque de fuerza bruta.</strong>
        <p>
          En la última hora:
          <template v-if="wpAttack.xmlrpc_hits >= wpAttack.threshold"><b>{{ wpAttack.xmlrpc_hits.toLocaleString() }}</b> intentos a <code>xmlrpc.php</code></template>
          <template v-if="wpAttack.xmlrpc_hits >= wpAttack.threshold && wpAttack.wplogin_hits >= wpAttack.threshold"> y </template>
          <template v-if="wpAttack.wplogin_hits >= wpAttack.threshold"><b>{{ wpAttack.wplogin_hits.toLocaleString() }}</b> intentos de login (<code>wp-login.php</code>)</template>.
          Activa la protección para cortarlo sin afectar a tu acceso.
        </p>
      </div>
      <BaseButton variant="primary" size="sm" icon="shield-fill-check" :loading="wpAttackBusy" @click="protectFromBanner">
        Activar protección
      </BaseButton>
    </div>

    <div v-if="loading" class="svq-skeleton" style="height:300px;border-radius:var(--r-lg)"></div>

    <template v-else-if="domain">
      <BaseTabs v-model="tab" :tabs="tabList" />

      <!-- ===== Overview ===== -->
      <div v-show="tab === 'overview'" class="dd-grid">
        <BaseCard title="Información" icon="info-circle">
          <div class="kv">
            <div v-if="!domain.mail_dns_only" class="kv__row"><span class="kv__k">Document root</span><span class="kv__v mono">{{ domain.public_html || '—' }}</span></div>
            <div class="kv__row"><span class="kv__k">IPv4</span>
              <span class="kv__v">
                <span class="mono">{{ domain.ipv4 || domain.server_ipv4 || '—' }}</span>
                <span v-if="domain.ipv4 || domain.server_ipv4" class="kv__tag">{{ domain.ipv4 ? 'dedicada' : 'compartida' }}</span>
              </span></div>
            <div class="kv__row"><span class="kv__k">IPv6</span><span class="kv__v mono">{{ domain.ipv6 || 'sin asignar' }}</span></div>
            <div v-if="!domain.mail_dns_only" class="kv__row"><span class="kv__k">Plantilla web</span>
              <span class="kv__v">
                {{ domain.applied_template_name || 'ninguna' }}
                <a href="#" class="kv__link" @click.prevent="tab = 'advanced'">{{ domain.applied_template_name ? 'cambiar' : 'elegir' }}</a>
              </span></div>
            <div class="kv__row"><span class="kv__k">Creado</span><span class="kv__v">{{ formatDate(domain.created_at) }}</span></div>
          </div>
        </BaseCard>

        <!-- Dominio solo correo/DNS: sin web. Resto de cards (SSL/PHP/cache…) ocultas. -->
        <BaseCard v-if="domain.mail_dns_only" title="Solo correo / DNS" icon="envelope">
          <p class="dd-muted">
            Este dominio no aloja la web aquí: su registro <strong>A</strong> apunta a otro servidor.
            En este panel solo se gestionan el <strong>correo</strong> y la <strong>zona DNS</strong>.
          </p>
          <div class="dd-actions-row">
            <BaseButton v-if="showMailLink" variant="subtle" size="sm" icon="envelope" tag="router-link" v-bind="{ to: '/mail' }">Ir a Correo</BaseButton>
            <BaseButton variant="subtle" size="sm" icon="diagram-3" tag="router-link" v-bind="{ to: '/dns' }">Ir a DNS</BaseButton>
          </div>
        </BaseCard>

        <BaseCard v-if="!domain.mail_dns_only" title="SSL" icon="shield-lock">
          <template #actions><StatusBadge :status="sslActive ? 'valid' : 'none'" :label="sslActive ? 'Activo' : 'Sin SSL'" /></template>
          <p class="dd-muted">{{ sslActive ? 'Certificado activo para este dominio.' : 'Este dominio no tiene certificado SSL.' }}</p>
          <BaseButton variant="subtle" size="sm" icon="shield-check" @click="tab = 'ssl'">Gestionar SSL</BaseButton>
        </BaseCard>

        <BaseCard v-if="!domain.mail_dns_only" title="PHP" icon="filetype-php">
          <template #actions><span class="mono dd-php">{{ domain.php_version || '—' }}</span></template>
          <p class="dd-muted">Versión y ajustes php.ini de este dominio.</p>
          <BaseButton variant="subtle" size="sm" icon="sliders" @click="tab = 'php'">Configurar PHP</BaseButton>
        </BaseCard>

        <BaseCard v-if="!domain.mail_dns_only" title="FastCGI cache" icon="lightning-charge">
          <template #actions>
            <StatusBadge :status="domain.fastcgi_cache_enabled ? 'active' : 'none'" :label="domain.fastcgi_cache_enabled ? 'Activa' : 'Off'" />
          </template>
          <p class="dd-muted">
            {{ domain.fastcgi_cache_enabled ? `Cache activa (TTL ${domain.fastcgi_cache_ttl_minutes || 60} min).` : 'Cache desactivada.' }}
          </p>
          <div class="dd-actions-row">
            <BaseButton variant="subtle" size="sm" :icon="domain.fastcgi_cache_enabled ? 'lightning-fill' : 'lightning'" @click="toggleCache" :loading="cacheSaving">
              {{ domain.fastcgi_cache_enabled ? 'Desactivar' : 'Activar' }}
            </BaseButton>
            <BaseButton v-if="domain.fastcgi_cache_enabled" variant="ghost" size="sm" icon="trash3" @click="purgeCache" :loading="cacheSaving">Purgar</BaseButton>
          </div>
        </BaseCard>

        <!-- Modo solo-lectura HTTP -->
        <BaseCard v-if="!domain.mail_dns_only" title="Modo solo-lectura" icon="slash-circle">
          <template #actions>
            <StatusBadge
              :status="domain.readonly_mode_enabled ? 'warning' : 'none'"
              :label="domain.readonly_mode_enabled ? 'Activo' : 'Off'"
            />
          </template>
          <p class="dd-muted">
            {{ domain.readonly_mode_enabled
              ? 'POST/PUT/DELETE bloqueados. Solo las IPs indicadas pueden escribir.'
              : 'Bloquea POST/PUT/DELETE/PATCH excepto desde IPs autorizadas. Útil para contener un sitio comprometido.' }}
          </p>
          <div v-if="showReadonlyForm" class="dd-readonly-form">
            <label class="dd-label">IPs/CIDRs autorizadas para escribir (una por línea)</label>
            <textarea
              v-model="readonlyIps"
              class="svq-input mono"
              rows="3"
              placeholder="1.2.3.4&#10;10.0.0.0/8&#10;(vacío = nadie puede hacer POST)"
            ></textarea>
            <div class="dd-actions-row">
              <BaseButton variant="primary" size="sm" icon="check2" :loading="readonlySaving" @click="saveReadonlyMode(true)">
                Activar
              </BaseButton>
              <BaseButton variant="ghost" size="sm" @click="showReadonlyForm = false">Cancelar</BaseButton>
            </div>
          </div>
          <div v-else class="dd-actions-row">
            <BaseButton
              v-if="!domain.readonly_mode_enabled"
              variant="subtle" size="sm" icon="slash-circle"
              @click="showReadonlyForm = true"
            >Activar modo solo-lectura</BaseButton>
            <BaseButton
              v-else
              variant="danger" size="sm" icon="slash-circle"
              :loading="readonlySaving"
              @click="saveReadonlyMode(false)"
            >Desactivar</BaseButton>
            <BaseButton
              v-if="domain.readonly_mode_enabled"
              variant="ghost" size="sm" icon="pencil"
              @click="editReadonlyIps"
            >Editar IPs</BaseButton>
          </div>
        </BaseCard>

        <!-- HTTP/3 (QUIC) -->
        <BaseCard v-if="!domain.mail_dns_only" title="HTTP/3 (QUIC)" icon="lightning-charge">
          <template #actions>
            <StatusBadge
              :status="domain.http3_enabled ? 'active' : 'none'"
              :label="domain.http3_enabled ? 'Activo' : 'Off'"
            />
          </template>
          <p class="dd-muted">
            {{ domain.http3_enabled
              ? 'HTTP/3 activo. El navegador usará QUIC (UDP 443) para conexiones más rápidas.'
              : 'HTTP/3 usa QUIC (UDP) para cargas más rápidas. Requiere SSL activo y nginx 1.25+.' }}
          </p>
          <p v-if="!domain.ssl_enabled" class="dd-muted" style="color:var(--warning)">
            <i class="bi bi-exclamation-triangle"></i> Requiere SSL activo en este dominio.
          </p>
          <div class="dd-actions-row">
            <BaseButton
              :variant="domain.http3_enabled ? 'danger' : 'subtle'"
              size="sm"
              :icon="domain.http3_enabled ? 'lightning' : 'lightning-charge'"
              :loading="http3Saving"
              :disabled="!domain.ssl_enabled && !domain.http3_enabled"
              @click="toggleHttp3"
            >
              {{ domain.http3_enabled ? 'Desactivar' : 'Activar HTTP/3' }}
            </BaseButton>
          </div>
        </BaseCard>

        <!-- Headers HTTP de seguridad -->
        <BaseCard v-if="!domain.mail_dns_only" title="Headers de seguridad" icon="shield-check">
          <template #actions>
            <StatusBadge
              :status="domain.security_headers_enabled ? 'active' : 'none'"
              :label="domain.security_headers_enabled ? 'Activo' : 'Off'"
            />
          </template>
          <p class="dd-muted">
            {{ domain.security_headers_enabled
              ? 'Headers de seguridad activos: X-Frame-Options, X-Content-Type-Options, Referrer-Policy, Permissions-Policy, X-XSS-Protection.'
              : 'Activa headers HTTP de seguridad para proteger a los visitantes del sitio. No afecta al contenido ni rompe scripts.' }}
          </p>
          <div class="dd-actions-row">
            <BaseButton
              :variant="domain.security_headers_enabled ? 'danger' : 'subtle'"
              size="sm"
              :icon="domain.security_headers_enabled ? 'shield-slash' : 'shield-check'"
              :loading="secHeadersSaving"
              @click="toggleSecurityHeaders"
            >
              {{ domain.security_headers_enabled ? 'Desactivar' : 'Activar headers' }}
            </BaseButton>
          </div>
        </BaseCard>

        <BaseCard v-if="!domain.mail_dns_only" title="Recursos" icon="hdd" class="dd-span2">
          <template #actions>
            <BaseButton variant="ghost" size="sm" icon="arrow-repeat" @click="loadDisk" :loading="diskLoading">Recalcular</BaseButton>
          </template>
          <div v-if="disk" class="disk-grid">
            <div class="disk-item"><span class="disk-k">public_html</span><span class="disk-v mono">{{ formatMB(disk.public_html_mb) }}</span></div>
            <div class="disk-item"><span class="disk-k">Logs</span><span class="disk-v mono">{{ formatMB(disk.logs_mb) }}</span></div>
            <div class="disk-item"><span class="disk-k">Total</span><span class="disk-v mono">{{ formatMB((disk.public_html_mb || 0) + (disk.logs_mb || 0)) }}</span></div>
          </div>
          <p v-else class="dd-muted">Pulsa «Recalcular» para medir el uso de disco.</p>
          <div v-if="resDay" class="disk-grid res-day">
            <div class="disk-item"><span class="disk-k">CPU media 24 h</span><span class="disk-v mono">{{ resDay.cpu_avg.toFixed(1) }}%</span></div>
            <div class="disk-item"><span class="disk-k">RAM media 24 h</span><span class="disk-v mono">{{ fmtResMB(resDay.mem_avg) }}</span></div>
            <div class="disk-item"><span class="disk-k">Saturaciones 24 h</span>
              <span class="disk-v mono" :class="{ 'res-warn': resDay.hits }">{{ resDay.hits }}</span></div>
          </div>
          <BaseButton v-if="resDay" variant="ghost" size="sm" icon="speedometer2" class="res-day-link"
                      @click="tab = 'resources'">Ver consumo</BaseButton>
        </BaseCard>

        <!-- Apps web (WP Toolkit / app detectada / instalador): solo si hay web
             aquí. Un dominio solo correo/DNS no aloja la web. -->
        <template v-if="!domain.mail_dns_only">
        <!-- WordPress detectado → tarjeta-resumen ligera (la gestión completa va
             en la pestaña "WordPress", que solo carga wp-cli al abrirla). -->
        <BaseCard
          v-if="detectedApp.app === 'wordpress'"
          title="WordPress" icon="wordpress" class="dd-span2">
          <div class="app-detected">
            <i class="bi bi-wordpress app-detected__icon"></i>
            <div>
              <p class="app-detected__title">WordPress detectado</p>
              <p class="dd-muted">Gestiona el sitio (plugins, temas, mantenimiento, acceso…) desde la pestaña WordPress.</p>
            </div>
          </div>
          <BaseButton variant="subtle" size="sm" icon="wordpress" @click="tab = 'wp'">Abrir WP Toolkit</BaseButton>
        </BaseCard>

        <!-- Laravel detectado → tarjeta-resumen; la gestión va en su pestaña -->
        <BaseCard
          v-else-if="detectedApp.app === 'laravel'"
          title="Laravel" icon="box-seam" class="dd-span2">
          <div class="app-detected">
            <i class="bi bi-box-seam app-detected__icon"></i>
            <div>
              <p class="app-detected__title">Laravel detectado</p>
              <p class="dd-muted">Diagnóstico, comandos artisan, .env, logs y tareas programadas desde la pestaña Laravel.</p>
            </div>
          </div>
          <BaseButton variant="subtle" size="sm" icon="box-seam" @click="tab = 'laravel'">Abrir Laravel</BaseButton>
        </BaseCard>

        <!-- App no gestionable ya instalada (Nextcloud/PrestaShop/otro) -->
        <BaseCard
          v-else-if="detectedApp.app && !['empty','wordpress'].includes(detectedApp.app)"
          title="Aplicación instalada" icon="box-seam" class="dd-span2">
          <div class="app-detected">
            <i class="bi bi-hdd-stack app-detected__icon"></i>
            <div>
              <p class="app-detected__title">{{ appLabel(detectedApp.app) }} detectado</p>
              <p class="dd-muted">Este dominio ya tiene contenido. El panel de gestión avanzado solo está disponible para WordPress; para esta app, gestiónala desde su propio backoffice.</p>
            </div>
          </div>
        </BaseCard>

        <!-- Dominio vacío → instalador -->
        <BaseCard v-else title="Instalar aplicación" icon="box-seam" class="dd-span2">
          <p class="dd-muted">Instala una aplicación lista para usar en este dominio (crea su base de datos y la configura).</p>
          <div class="app-install">
            <div class="app-install__row">
              <label class="app-field">
                <span>Aplicación</span>
                <select class="svq-select" v-model="appForm.app">
                  <option value="wordpress">WordPress</option>
                  <option value="laravel">Laravel</option>
                  <option value="nextcloud">Nextcloud</option>
                  <option value="prestashop">PrestaShop</option>
                </select>
              </label>
              <label class="app-field" v-if="appNeedsAdmin">
                <span>Usuario admin</span>
                <input class="svq-input" v-model="appForm.admin_user" placeholder="admin" />
              </label>
            </div>
            <div class="app-install__row" v-if="appNeedsAdmin">
              <label class="app-field">
                <span>Contraseña admin</span>
                <input class="svq-input" v-model="appForm.admin_password" type="text" placeholder="mín. 8 caracteres" />
              </label>
              <label class="app-field" v-if="appNeedsEmail">
                <span>Email admin</span>
                <input class="svq-input" v-model="appForm.admin_email" type="email" :placeholder="`admin@${domain.domain_name}`" />
              </label>
            </div>
            <div class="app-install__row" v-if="appForm.app === 'wordpress'">
              <label class="app-field">
                <span>Idioma</span>
                <select class="svq-select" v-model="appForm.locale">
                  <option v-for="l in wpLocales" :key="l.code" :value="l.code">{{ l.label }}</option>
                </select>
              </label>
            </div>
            <p v-if="appForm.app === 'laravel'" class="dd-muted"><i class="bi bi-info-circle"></i> Laravel se instala sin usuario admin (lo defines en tu app). Servirá desde <code>/public</code> automáticamente.</p>
            <p v-else-if="appForm.app === 'nextcloud'" class="dd-muted"><i class="bi bi-info-circle"></i> Nextcloud se instala desatendido con esta cuenta admin. La primera carga puede tardar unos segundos.</p>
            <p v-else-if="appForm.app === 'prestashop'" class="dd-muted"><i class="bi bi-info-circle"></i> PrestaShop se instala desatendido. Entrarás al back office con tu <strong>email</strong> y contraseña; la URL de admin se mostrará al terminar.</p>
            <div class="app-install__foot">
              <small class="dd-muted"><i class="bi bi-exclamation-triangle"></i> El dominio debe estar vacío (sin web previa).</small>
              <BaseButton variant="primary" size="sm" icon="download" :loading="installing" @click="doInstallApp">Instalar</BaseButton>
            </div>
            <div v-if="installResult" class="app-result">
              <p class="app-result__title"><i class="bi bi-check-circle-fill"></i> {{ installResult.message }}</p>
              <div class="app-result__row"><span>URL</span><a :href="installResult.data.url" target="_blank" class="mono">{{ installResult.data.url }}</a></div>
              <div class="app-result__row" v-if="installResult.data.admin_url"><span>Admin</span><a :href="installResult.data.admin_url" target="_blank" class="mono">{{ installResult.data.admin_url }}</a></div>
              <div class="app-result__row" v-if="installResult.data.admin_user"><span>Usuario</span><span class="mono">{{ installResult.data.admin_user }}</span></div>
              <div class="app-result__row" v-if="installResult.data.warning"><span>Aviso</span><span style="color:var(--warning)">{{ installResult.data.warning }}</span></div>
            </div>
          </div>
        </BaseCard>
        </template>

        <BaseCard title="Acciones rápidas" icon="lightning-charge">
          <div class="quick-col">
            <BaseButton v-if="!domain.mail_dns_only" variant="ghost" size="sm" icon="diagram-3" block @click="tab = 'ipv6'">Gestionar IPv6</BaseButton>
            <BaseButton v-if="!domain.mail_dns_only" variant="ghost" size="sm" icon="download" block :loading="downloading" @click="downloadSite">{{ downloadLabel }}</BaseButton>
            <BaseButton v-if="!domain.is_suspended" variant="ghost" size="sm" icon="pause-circle" block @click="suspend">Suspender</BaseButton>
            <BaseButton v-else variant="ghost" size="sm" icon="play-circle" block @click="unsuspend">Reactivar</BaseButton>
            <BaseButton variant="danger" size="sm" icon="trash" block :loading="removing" @click="remove">{{ removing ? 'Eliminando…' : 'Eliminar dominio' }}</BaseButton>
          </div>
        </BaseCard>
      </div>

      <!-- ===== WordPress (WP Toolkit) ===== -->
      <!-- v-if (no v-show): se monta SOLO al abrir la pestaña, así wp-cli (lento,
           ~2s/llamada) no corre al entrar al dominio. -->
      <WpManager
        v-if="tab === 'wp' && detectedApp.app === 'wordpress'"
        :domain-id="domainId"
        :domain-name="domain.domain_name"
      />

      <!-- ===== Laravel ===== -->
      <!-- v-if: artisan se lanza como el usuario; solo al abrir la pestaña. -->
      <LaravelManager
        v-if="tab === 'laravel' && detectedApp.app === 'laravel'"
        :domain-id="domainId"
        :domain-name="domain.domain_name"
        @changed="reloadDomain"
      />

      <!-- ===== Aplicación (proceso propio tras nginx) ===== -->
      <AppManager
        v-if="tab === 'application'"
        :domain-id="domainId"
        @changed="reloadDomain"
      />

      <!-- ===== Composer (dependencias PHP del proyecto) ===== -->
      <!-- v-if (no v-show): se monta SOLO al abrir la pestaña; composer show/status
           lanzan procesos como el usuario y no deben correr al entrar al dominio. -->
      <ComposerManager
        v-if="tab === 'composer'"
        :domain-id="domainId"
        :domain-name="domain.domain_name"
      />

      <!-- ===== SSL ===== -->
      <BaseCard v-show="tab === 'ssl'" title="Certificado SSL" icon="shield-lock">
        <SSLManager :domain="domain" @reload="reloadDomain" />
      </BaseCard>

      <!-- ===== PHP ===== -->
      <BaseCard v-show="tab === 'php'" title="Configuración PHP" icon="filetype-php">
        <template #actions>
          <select class="svq-select svq-select--sm" :value="domain.php_version" @change="changePHP($event.target.value)">
            <option v-for="v in phpVersions" :key="v" :value="v">PHP {{ v }}{{ deprecatedPhp.includes(v) ? ' ⚠ sin soporte (EOL)' : '' }}</option>
          </select>
        </template>
        <div v-if="phpLoading" class="svq-skeleton" style="height:200px"></div>
        <div v-else>
          <p v-if="deprecatedPhp.includes(domain.php_version)" class="dd-muted" style="color:var(--warning)">
            <i class="bi bi-exclamation-triangle"></i>
            PHP {{ domain.php_version }} está sin soporte de seguridad oficial (EOL). Úsala solo si el sitio lo requiere.
          </p>
          <p class="dd-muted">Ajustes php.ini propios (vacío = valor global del servidor). No puedes superar el límite del servidor.</p>
          <div class="php-table">
            <div class="php-row php-row--head">
              <span>Directiva</span><span>Valor</span><span>Servidor</span>
            </div>
            <div class="php-row" v-for="(spec, key) in phpDirectives" :key="key">
              <div>
                <div class="php-label">{{ spec.label }}</div>
                <code class="php-code">{{ key }}</code>
              </div>
              <div>
                <select v-if="spec.type === 'bool'" class="svq-input" v-model="phpForm[key]">
                  <option value="">(servidor)</option><option value="On">On</option><option value="Off">Off</option>
                </select>
                <input v-else class="svq-input" v-model="phpForm[key]" :placeholder="phpDefaults[key] || '(servidor)'">
              </div>
              <div class="php-server mono">{{ phpDefaults[key] ?? '—' }}</div>
            </div>
          </div>
          <div class="dd-form-foot">
            <small class="dd-muted">
              <i class="bi bi-info-circle"></i>
              <span v-if="phpHasPool" style="color:var(--success)"> Pool dedicado activo</span>
              <span v-else> Usando php.ini global</span>
            </small>
            <BaseButton variant="primary" size="sm" :loading="phpSaving" @click="savePhp">Guardar y aplicar</BaseButton>
          </div>
        </div>
      </BaseCard>

      <!-- ===== Recursos del pool PHP-FPM (tarjeta propia) ===== -->
      <BaseCard v-show="tab === 'php'" title="Funciones de sistema" icon="terminal">
        <template #actions>
          <StatusBadge :status="domain.php_hardening_relaxed ? 'warning' : 'active'"
                       :label="domain.php_hardening_relaxed ? 'Permitidas' : 'Bloqueadas'" />
        </template>
        <p class="dd-muted">
          Por seguridad, PHP no puede ejecutar programas del servidor desde este dominio (<code>exec</code>,
          <code>system</code>, <code>shell_exec</code>, <code>passthru</code>, <code>proc_open</code>, <code>popen</code>).
          Son las funciones que usa casi todo el malware para tomar el control de una web hackeada.
        </p>
        <p class="dd-muted">
          Permítelas <strong>solo si una aplicación legítima lo necesita</strong> y lo indica en sus requisitos (algunas
          herramientas de copias, conversores de imágenes o vídeo, Nextcloud con ciertas apps…). El aislamiento del sitio
          (<code>open_basedir</code>) se mantiene siempre y el cambio afecta únicamente a este dominio.
        </p>
        <div class="adv-actions">
          <BaseButton :variant="domain.php_hardening_relaxed ? 'primary' : 'subtle'"
                      :icon="domain.php_hardening_relaxed ? 'shield-lock' : 'unlock'"
                      :loading="hardeningSaving" @click="toggleHardening">
            {{ domain.php_hardening_relaxed ? 'Volver a bloquearlas (recomendado)' : 'Permitir funciones de sistema' }}
          </BaseButton>
        </div>
      </BaseCard>

      <BaseCard v-show="tab === 'php'" title="Recursos del pool PHP-FPM" icon="cpu">
        <div class="fpm-block">
          <p class="dd-muted" style="margin:0 0 1rem">
            Controla cuántos procesos PHP levanta este dominio (consumo de RAM/CPU).
            Elige un perfil o ajústalo a mano.
          </p>

          <div v-if="!fpmLoaded" class="svq-skeleton" style="height:90px"></div>
            <div v-else>
              <!-- Presets -->
              <div class="fpm-presets">
                <button v-for="(p, key) in fpmPresets" :key="key" type="button"
                        class="fpm-preset" :class="{ 'is-active': fpmPreset === key }"
                        @click="selectFpmPreset(key)">
                  <span class="fpm-preset-name">{{ p.label }}</span>
                  <span class="fpm-preset-desc">{{ p.description }}</span>
                </button>
              </div>

              <!-- Ajuste manual (avanzado, colapsable) -->
              <button type="button" class="fpm-advanced-toggle" @click="fpmAdvanced = !fpmAdvanced">
                <i class="bi" :class="fpmAdvanced ? 'bi-chevron-down' : 'bi-chevron-right'"></i>
                Ajuste manual avanzado
              </button>
              <div v-show="fpmAdvanced" class="fpm-manual">
                <div class="fpm-field">
                  <label>Modo (pm)</label>
                  <select class="svq-input" v-model="fpmManual.pm">
                    <option value="ondemand">ondemand — procesos solo bajo demanda (menos RAM)</option>
                    <option value="dynamic">dynamic — mantiene procesos listos (más rápido)</option>
                    <option value="static">static — número fijo de procesos</option>
                  </select>
                </div>
                <div class="fpm-field">
                  <label>Máx. procesos (max_children)</label>
                  <input class="svq-input" type="number" min="1" :max="fpmCaps['pm.max_children']"
                         v-model.number="fpmManual['pm.max_children']" />
                  <small class="dd-muted">Tope del servidor: {{ fpmCaps['pm.max_children'] }}</small>
                </div>
                <div class="fpm-field">
                  <label>Peticiones por proceso (max_requests)</label>
                  <input class="svq-input" type="number" min="0" :max="fpmCaps['pm.max_requests']"
                         v-model.number="fpmManual['pm.max_requests']" />
                  <small class="dd-muted">Recicla el proceso tras N peticiones (mitiga fugas de memoria)</small>
                </div>
                <template v-if="fpmManual.pm === 'dynamic'">
                  <div class="fpm-field">
                    <label>Procesos iniciales (start_servers)</label>
                    <input class="svq-input" type="number" min="1" v-model.number="fpmManual['pm.start_servers']" />
                  </div>
                  <div class="fpm-field">
                    <label>Mín. en reserva (min_spare_servers)</label>
                    <input class="svq-input" type="number" min="1" v-model.number="fpmManual['pm.min_spare_servers']" />
                  </div>
                  <div class="fpm-field">
                    <label>Máx. en reserva (max_spare_servers)</label>
                    <input class="svq-input" type="number" min="1" v-model.number="fpmManual['pm.max_spare_servers']" />
                  </div>
                </template>
                <div class="fpm-field" v-if="fpmManual.pm === 'ondemand'">
                  <label>Timeout de inactividad (idle_timeout)</label>
                  <input class="svq-input" v-model="fpmManual['pm.process_idle_timeout']" placeholder="10s" />
                </div>
              </div>

              <div class="dd-form-foot">
                <small class="dd-muted">
                  <i class="bi bi-cpu"></i>
                  RAM estimada en pico: ~{{ fpmEstimatedRamMb }} MB
                  <span style="opacity:.7">({{ fpmEffectiveChildren }} procesos × ~40 MB)</span>
                </small>
                <BaseButton variant="primary" size="sm" :loading="fpmSaving" @click="saveFpm">
                  Aplicar recursos
                </BaseButton>
              </div>
            </div>
        </div>
      </BaseCard>

      <!-- ===== Redis dedicado (caché de objetos) ===== -->
      <BaseCard v-show="tab === 'php'" title="Redis — caché de objetos" icon="lightning-charge">
        <div v-if="!redisLoaded" class="svq-skeleton" style="height:70px"></div>
        <div v-else-if="!redisStatus.available" class="dd-muted">
          Redis no está disponible en este servidor.
        </div>
        <div v-else>
          <p class="dd-muted" style="margin:0 0 1rem">
            Instancia Redis <strong>privada de este dominio</strong> para caché de
            objetos (WordPress/WooCommerce, Laravel, Magento…): reduce mucho las
            consultas a la base de datos, sobre todo con usuarios logueados y
            carritos. Aislada del resto de dominios (socket unix propio, solo tu
            PHP puede conectar) y con memoria acotada.
          </p>

          <label class="adv-switch">
            <input type="checkbox" v-model="redisEnabled" /> Activar Redis para este dominio
          </label>

          <div v-if="redisEnabled" class="mig-grid" style="margin-top:var(--sp-3)">
            <label class="adv-field"><span class="adv-label">Memoria máxima</span>
              <select class="svq-input" v-model.number="redisMaxMemory">
                <option v-for="mb in redisMemoryOptions" :key="mb" :value="mb">{{ mb }} MB</option>
              </select></label>
          </div>

          <div v-if="redisStatus.enabled" style="margin-top:var(--sp-3)">
            <p style="margin:0 0 .35rem">
              <StatusBadge :status="redisStatus.active ? 'active' : 'error'"
                           :label="redisStatus.active ? 'En ejecución' : 'Parado'" />
              <span v-if="redisStatus.used_memory_mb != null" class="dd-muted" style="margin-left:.6rem">
                {{ redisStatus.used_memory_mb }} MB usados de {{ redisStatus.maxmemory_mb }} MB
              </span>
            </p>
            <p class="dd-muted" style="margin:0">
              Socket: <code>{{ redisStatus.socket }}</code>
            </p>
            <details style="margin-top:.5rem" :open="!isLaravelDomain">
              <summary class="dd-muted" style="cursor:pointer">Cómo activarlo en WordPress (3 pasos)</summary>
              <ol style="margin:.6rem 0 0;padding-left:1.2rem">
                <li style="margin-bottom:.5rem">
                  Añade estas dos líneas a tu <code>wp-config.php</code>
                  (antes de la línea <em>"That's all, stop editing"</em>):
                  <pre class="adv-example__code mono" style="margin-top:.35rem">define('WP_REDIS_SCHEME', 'unix');
define('WP_REDIS_PATH', '{{ redisStatus.socket }}');</pre>
                </li>
                <li style="margin-bottom:.5rem">
                  Instala y activa el plugin
                  <a href="https://wordpress.org/plugins/redis-cache/" target="_blank" rel="noopener">
                    <strong>Redis Object Cache</strong></a> (de Till Krüss)
                  desde Plugins → Añadir nuevo.
                </li>
                <li>
                  En <em>Ajustes → Redis</em> pulsa <strong>"Enable Object Cache"</strong>.
                  Ese botón instala el conector (<code>wp-content/object-cache.php</code>);
                  sin él, los defines por sí solos no hacen nada.
                  Debe quedar en <strong>"Status: Connected"</strong>.
                </li>
              </ol>
              <p class="dd-muted" style="margin:.5rem 0 0;font-size:.85em">
                <i class="bi bi-info-circle"></i>
                Si dice "Not connected": revisa que los defines estén <em>antes</em> del
                "stop editing" y que la ruta del socket sea exactamente la de arriba.
              </p>
            </details>
            <details style="margin-top:.5rem" :open="isLaravelDomain">
              <summary class="dd-muted" style="cursor:pointer">Cómo activarlo en Laravel (3 pasos)</summary>
              <ol style="margin:.6rem 0 0;padding-left:1.2rem">
                <li style="margin-bottom:.5rem">
                  Comprueba que el PHP del dominio tiene la extensión <strong>redis</strong>
                  (pestaña PHP → Extensiones). Es la que usa Laravel por defecto
                  (<code>phpredis</code>); no hace falta instalar nada con Composer.
                </li>
                <li style="margin-bottom:.5rem">
                  En el <code>.env</code> del proyecto, apunta Redis al socket (el puerto
                  <code>0</code> indica que es un socket, no una conexión de red) y
                  usa Redis para la caché:
                  <pre class="adv-example__code mono" style="margin-top:.35rem">REDIS_CLIENT=phpredis
REDIS_HOST={{ redisStatus.socket }}
REDIS_PORT=0
REDIS_PASSWORD=null

CACHE_STORE=redis</pre>
                  <span class="dd-muted" style="font-size:.85em">
                    En Laravel 10 o anterior la variable es <code>CACHE_DRIVER=redis</code>.
                    Opcional: <code>SESSION_DRIVER=redis</code> para las sesiones (si Redis
                    se reinicia, los usuarios tendrán que volver a iniciar sesión).
                  </span>
                </li>
                <li>
                  Recarga la configuración desde la terminal, en la carpeta del proyecto:
                  <pre class="adv-example__code mono" style="margin-top:.35rem">php artisan config:clear
php artisan tinker --execute="Cache::put('svq', 'ok', 60); echo Cache::get('svq');"</pre>
                  Si imprime <code>ok</code>, ya está funcionando. Si tenías la configuración
                  cacheada en producción, vuelve a ejecutar <code>php artisan config:cache</code>.
                </li>
              </ol>
              <p class="dd-muted" style="margin:.5rem 0 0;font-size:.85em">
                <i class="bi bi-exclamation-triangle"></i>
                No uses este Redis para las colas (<code>QUEUE_CONNECTION</code>): no guarda
                nada en disco y los trabajos pendientes se perderían al reiniciarse. Para
                colas usa <code>database</code>.
              </p>
            </details>
          </div>

          <div class="dd-form-foot" style="margin-top:var(--sp-3)">
            <small class="dd-muted"><i class="bi bi-lightning-charge"></i>
              Sin persistencia en disco: es una caché volátil.</small>
            <BaseButton variant="primary" size="sm" :loading="redisSaving" @click="saveRedis">
              Aplicar
            </BaseButton>
          </div>
        </div>
      </BaseCard>

      <!-- ===== Red: IPv4 + IPv6 ===== -->
      <BaseCard v-show="tab === 'ipv6'" title="IPv4" icon="hdd-network">
        <p class="dd-muted">
          IP por la que responde la web de este dominio. Por defecto usa la <strong>IP principal del servidor</strong>,
          compartida con el resto de dominios, que es lo normal. Una IP <strong>dedicada</strong> solo hace falta en casos
          concretos: una reputación de correo propia, separar un cliente del resto o requisitos de un proveedor externo.
        </p>
        <p class="dd-muted">
          Al cambiarla se regenera la configuración web, el correo del dominio pasa a salir por esa IP y los registros
          <code>A</code> de su zona DNS que apuntaban a la IP anterior pasan a la nueva (los que apuntan a otras IPs no se tocan).
        </p>
        <div class="adv-field">
          <select class="svq-input" v-model="ipv4Sel" :disabled="ipv4Saving">
            <option :value="null">IP principal del servidor{{ domain.server_ipv4 ? ` (${domain.server_ipv4})` : '' }} — compartida</option>
            <option v-for="ip in serverIps" :key="ip.address" :value="ip.address">
              {{ ip.address }}{{ ip.note ? ' — ' + ip.note : '' }}
            </option>
          </select>
        </div>
        <div class="adv-actions">
          <BaseButton variant="primary" icon="check2" :loading="ipv4Saving"
                      :disabled="(ipv4Sel || null) === (domain.ipv4 || null)" @click="saveIpv4">Aplicar</BaseButton>
          <small v-if="!serverIps.length" class="dd-muted">El servidor no tiene IPs adicionales registradas (Administración → IPs).</small>
        </div>
      </BaseCard>

      <BaseCard v-show="tab === 'aliases'" title="Dominios alias" icon="link-45deg">
        <p class="dd-muted">
          Otros dominios que llevan a esta web, por ejemplo <code>{{ aliasExample }}</code> además de
          <code>{{ domain.domain_name }}</code>. Por defecto <strong>redirigen</strong> al dominio principal (lo recomendable
          para buscadores: una sola dirección buena); también pueden <strong>mostrar la misma web</strong> con su propio nombre.
          El alias y su <code>www.</code> se añaden al certificado SSL en cuanto apunten a este servidor.
        </p>
        <div v-if="aliases.length" class="alias-list">
          <div v-for="a in aliases" :key="a.id" class="alias-row">
            <div class="alias-row__name">
              <span class="mono">{{ a.alias_name }}</span>
              <StatusBadge v-if="!a.points_here" status="warning" label="No apunta aquí" />
              <StatusBadge v-else-if="aliasData.ssl_enabled" :status="a.in_certificate ? 'valid' : 'warning'"
                           :label="a.in_certificate ? 'SSL' : 'Sin SSL todavía'" />
              <StatusBadge v-if="a.has_dns_zone" status="active" label="DNS aquí" :dot="false" />
              <BaseButton v-else-if="!a.points_here" variant="subtle" size="sm" icon="diagram-3" :disabled="aliasBusy"
                          @click="createAliasDns(a)" title="Crea su zona DNS en este panel (NS + A + www)">Crear zona DNS</BaseButton>
            </div>
            <select class="svq-input alias-row__mode" :value="a.redirect ? 'redirect' : 'serve'"
                    :disabled="aliasBusy" @change="setAliasMode(a, $event.target.value === 'redirect')">
              <option value="redirect">Redirige a {{ domain.domain_name }}</option>
              <option value="serve">Muestra la misma web</option>
            </select>
            <BaseButton variant="ghost" size="sm" icon="trash3" :disabled="aliasBusy" @click="removeAlias(a)" />
          </div>
        </div>
        <EmptyState v-else-if="aliasLoaded" icon="link-45deg" title="Sin dominios alias"
                    description="Añade otros dominios del cliente que deban llevar a esta web." />
        <div class="alias-add">
          <input class="svq-input mono" v-model="aliasNew" :placeholder="aliasExample" :disabled="aliasBusy"
                 @keyup.enter="addAlias" />
          <select class="svq-input" v-model="aliasNewMode" :disabled="aliasBusy">
            <option value="redirect">Redirigir (recomendado)</option>
            <option value="serve">Mostrar la misma web</option>
          </select>
          <BaseButton variant="primary" icon="plus-lg" :loading="aliasBusy" :disabled="!aliasNew.trim()" @click="addAlias">Añadir</BaseButton>
        </div>
        <p v-if="aliases.some(a => !a.points_here) && aliasData.dns" class="dd-muted alias-dns">
          <i class="bi bi-info-circle"></i>
          Para que un alias funcione, su DNS tiene que apuntar aquí:
          <span v-if="aliasData.dns.A">registro <code>A</code> → <code>{{ aliasData.dns.A }}</code></span>
          <span v-if="aliasData.dns.AAAA"> y <code>AAAA</code> → <code>{{ aliasData.dns.AAAA }}</code></span>
          (para el alias y su <code>www</code>).
          <template v-if="aliasData.main_dns_here">
            La zona DNS de cada alias se crea sola en este panel; solo falta que en su registrador use
            los mismos nameservers que <code>{{ domain.domain_name }}</code>. Puede tardar unas horas en propagarse.
          </template>
          <template v-else>
            Si el DNS lo lleva este panel, pulsa «Crear zona DNS»; si lo lleva otro proveedor, añade allí esos registros.
          </template>
        </p>
        <div v-if="aliasData.ssl_enabled && aliases.some(a => a.points_here && !a.in_certificate)" class="adv-actions">
          <BaseButton variant="subtle" size="sm" icon="shield-check" :loading="aliasBusy" @click="retryAliasSsl">
            Añadir al certificado los alias que ya apuntan aquí
          </BaseButton>
        </div>
      </BaseCard>

      <BaseCard v-show="tab === 'ipv6'" title="IPv6" icon="diagram-3">
        <IPv6Manager :domain="domain" @reload="reloadDomain" />
      </BaseCard>

      <!-- ===== Protección: acceso por país/IP + límite de peticiones + bots ===== -->
      <BaseCard v-show="tab === 'bots'" title="Acceso por país e IP" icon="globe2">
        <template #actions>
          <StatusBadge :status="accActive ? 'active' : 'none'" :label="accActive ? 'Activo' : 'Off'" />
        </template>
        <p class="dd-muted">
          Decide desde qué países (o IPs) se puede entrar a esta web. Quien no pueda recibe un error <code>403</code>.
          La verificación del certificado SSL queda siempre abierta, así que las renovaciones no se rompen.
        </p>
        <div v-if="!acc" class="svq-skeleton" style="height:160px"></div>
        <template v-else>
          <div class="acc-me">
            <i class="bi bi-person-badge"></i>
            Tu conexión: <code>{{ acc.me.ip || '¿?' }}</code>
            <span v-if="acc.me.country">· {{ countryName(acc.me.country) }}</span>
          </div>

          <div class="acc-sec">
            <h4 class="acc-title">Toda la web</h4>
            <div class="acc-modes">
              <label v-for="m in accModes" :key="m.key" class="acc-mode" :class="{ on: accForm.site_mode === m.key }">
                <input type="radio" :value="m.key" v-model="accForm.site_mode" />
                <span><strong>{{ m.label }}</strong><small>{{ m.desc }}</small></span>
              </label>
            </div>
            <CountryPicker v-if="accForm.site_mode !== 'off'" v-model="accForm.site_countries"
                           :countries="acc.countries"
                           :placeholder="accForm.site_mode === 'allow' ? 'Elige los países que SÍ pueden entrar' : 'Elige los países que NO pueden entrar'" />
            <p v-if="accForm.site_mode === 'allow'" class="dd-muted acc-hint">
              Los buscadores también vienen de fuera (Google rastrea desde EE. UU.): si la web vive de Google, mejor
              «todos menos» o limitar solo el acceso de administración.
            </p>
          </div>

          <div v-if="detectedApp.app === 'wordpress' || accForm.login_countries.length" class="acc-sec">
            <h4 class="acc-title">Acceso de administración de WordPress</h4>
            <p class="dd-muted">
              <code>wp-login.php</code>, <code>wp-admin</code> y <code>xmlrpc.php</code> solo desde estos países; la web
              pública sigue abierta. Corta de raíz casi todos los ataques de contraseña. Vacío = sin límite.
            </p>
            <CountryPicker v-model="accForm.login_countries" :countries="acc.countries"
                           placeholder="Sin límite: se puede entrar desde cualquier país" />
          </div>

          <div class="acc-sec">
            <label class="acc-mode" :class="{ on: accForm.cloudflare_only }">
              <input type="checkbox" v-model="accForm.cloudflare_only" />
              <span>
                <strong>Solo tráfico desde Cloudflare</strong>
                <small>
                  Para webs con el proxy de Cloudflare activo (nube naranja): quien entre directo a la IP
                  del servidor, saltándose el cortafuegos de Cloudflare, recibe un <code>403</code>. Los rangos de
                  Cloudflare se actualizan solos cada día. Las IPs siempre permitidas siguen entrando directas.
                </small>
              </span>
            </label>
          </div>

          <div class="acc-sec acc-ips">
            <label>
              <span class="acc-title">IPs siempre permitidas</span>
              <textarea class="svq-input mono" rows="3" v-model="accAllowText" placeholder="Una por línea: 1.2.3.4 o 10.0.0.0/8"></textarea>
              <small class="dd-muted">Entran aunque su país no esté permitido (la oficina, una VPN, tu casa…).</small>
              <BaseButton v-if="acc.me.ip && !accHasMyIp" variant="ghost" size="sm" icon="plus" @click="addMyIp">
                Añadir mi IP
              </BaseButton>
            </label>
            <label>
              <span class="acc-title">IPs bloqueadas</span>
              <textarea class="svq-input mono" rows="3" v-model="accBlockText" placeholder="Una por línea: 5.6.7.8 o 5.6.7.0/24"></textarea>
              <small class="dd-muted">Nunca entran a esta web, vengan de donde vengan.</small>
            </label>
          </div>

          <div v-if="accError" class="alert alert-danger small">{{ accError }}</div>
          <div class="adv-actions">
            <BaseButton variant="primary" icon="check2" :loading="accSaving" :disabled="!accChanged" @click="saveAccess()">
              Guardar y aplicar
            </BaseButton>
            <small v-if="accSaving" class="dd-muted">La primera vez que se usa un país puede tardar unos segundos.</small>
          </div>
        </template>
      </BaseCard>

      <!-- ===== Escaneo de malware ===== -->
      <BaseCard v-show="tab === 'bots'" title="Escaneo de malware" icon="bug">
        <template #actions>
          <StatusBadge v-if="mw" :status="mwOpenHigh ? 'error' : mwOpen ? 'warning' : 'active'"
                       :label="mwOpenHigh ? `${mwOpenHigh} grave(s)` : mwOpen ? `${mwOpen} a revisar` : 'Limpio'" />
          <BaseButton variant="ghost" size="sm" icon="search" :loading="mwScanning || mw?.running"
                      :disabled="mw?.running" @click="mwScan">Escanear ahora</BaseButton>
        </template>
        <p class="dd-muted">
          Busca código malicioso en los ficheros de la web: compara WordPress y sus plugins con los originales de
          wordpress.org, y revisa el PHP con reglas contra puertas traseras, webshells y código ofuscado. Nunca borra
          nada: tú decides si un fichero va a la cuarentena (sale de la web y se puede restaurar) o es legítimo.
        </p>
        <div v-if="!mw" class="svq-skeleton" style="height:90px"></div>
        <template v-else>
          <p class="dd-muted mw-last">
            <template v-if="mw.running">
              <span class="mw-progress">
                <span class="mw-progress__head">
                  <span class="spinner"></span>
                  <span>{{ (mw.last_scan && mw.last_scan.status === 'running' && mw.last_scan.phase) || 'Escaneando… (con prioridad mínima: puede tardar unos minutos)' }}</span>
                  <strong v-if="mw.last_scan && mw.last_scan.status === 'running'">{{ mw.last_scan.progress || 0 }}%</strong>
                </span>
                <span v-if="mw.last_scan && mw.last_scan.status === 'running'" class="mw-progress__bar">
                  <span class="mw-progress__fill" :style="{ width: (mw.last_scan.progress || 0) + '%' }"></span>
                </span>
              </span>
            </template>
            <template v-else-if="mw.global_running"><span class="spinner"></span> El escaneo general del servidor está revisando otras webs; esta se revisará en su turno.
              <template v-if="mw.last_scan"> Último escaneo de esta web: {{ formatDateTime(mw.last_scan.finished_at || mw.last_scan.started_at) }}.</template></template>
            <template v-else-if="mw.last_scan">Último escaneo: {{ formatDateTime(mw.last_scan.finished_at || mw.last_scan.started_at) }}
              · {{ mw.last_scan.files_seen }} ficheros ({{ mw.last_scan.files_checked }} revisados por ser nuevos o cambiados)
              <span v-if="mw.last_scan.status === 'error'" class="mw-err">· error: {{ mw.last_scan.error }}</span></template>
            <template v-else>Aún no se ha escaneado esta web.</template>
            <span v-if="!mw.nightly"> · El escaneo nocturno automático está desactivado en el servidor.</span>
          </p>
          <div v-if="!mw.findings.length && mw.last_scan" class="stats-state"><i class="bi bi-shield-check"></i> No se ha encontrado nada sospechoso.</div>
          <div v-for="f in mw.findings" :key="f.id" class="mw-item" :class="'mw-' + f.status">
            <div class="mw-head">
              <span class="mw-sev" :class="f.severity === 'alta' ? 'is-high' : 'is-med'">{{ f.severity }}</span>
              <code class="mw-path">{{ f.path }}</code>
              <span v-if="f.status === 'quarantined'" class="mw-tag">en cuarentena</span>
              <span v-else-if="f.status === 'ignored'" class="mw-tag">marcado como legítimo</span>
            </div>
            <ul class="mw-rules"><li v-for="r in f.rules" :key="r.id">{{ r.desc }}</li></ul>
            <pre v-if="f.snippet" class="mw-snippet mono">{{ f.snippet }}</pre>
            <div class="mw-actions">
              <BaseButton v-if="f.status === 'open' || f.status === 'ignored'" variant="danger" size="sm" icon="archive"
                          :loading="mwBusy === f.id" @click="mwAct(f, 'quarantine')">Cuarentena</BaseButton>
              <BaseButton v-if="f.status === 'open'" variant="ghost" size="sm" icon="check2"
                          :loading="mwBusy === f.id" @click="mwAct(f, 'ignore')">Es legítimo</BaseButton>
              <BaseButton v-if="f.status === 'ignored'" variant="ghost" size="sm" icon="arrow-counterclockwise"
                          :loading="mwBusy === f.id" @click="mwAct(f, 'reopen')">Volver a avisar</BaseButton>
              <BaseButton v-if="f.status === 'quarantined'" variant="ghost" size="sm" icon="box-arrow-up"
                          :loading="mwBusy === f.id" @click="mwAct(f, 'restore')">Restaurar</BaseButton>
              <small class="dd-muted">Visto el {{ formatDateTime(f.first_seen) }}</small>
            </div>
          </div>
          <p v-if="mw.findings.some(f => f.source === 'wp-core' || f.source === 'wp-plugin')" class="dd-muted acc-hint">
            Un fichero de WordPress o de un plugin modificado se arregla reinstalándolo (WordPress → actualizar o reinstalar
            el plugin): si lo mandas a la cuarentena, la web puede dejar de funcionar hasta entonces.
          </p>
        </template>
      </BaseCard>

      <!-- ===== Protección con contraseña (httpauth): toda la web o carpetas ===== -->
      <BaseCard v-show="tab === 'bots'" title="Protección con contraseña" icon="lock">
        <template #actions>
          <StatusBadge :status="domain.httpauth_enabled || domain.httpauth_folders?.length ? 'active' : 'none'"
                       :label="domain.httpauth_enabled ? 'Toda la web'
                               : domain.httpauth_folders?.length ? `${domain.httpauth_folders.length} carpeta(s)` : 'Off'" />
        </template>
        <p class="dd-muted">
          Pide usuario y contraseña (autenticación básica HTTP) antes de entrar. Para una web en pruebas, toda la
          web; para una zona privada (<code>/admin</code>, <code>/descargas</code>…), solo esas carpetas y el resto
          sigue abierto. La verificación del certificado SSL queda siempre fuera.
        </p>
        <div class="acc-modes">
          <label v-for="m in authModes" :key="m.key" class="acc-mode" :class="{ on: authMode === m.key }">
            <input type="radio" :value="m.key" v-model="authMode" />
            <span><strong>{{ m.label }}</strong><small>{{ m.desc }}</small></span>
          </label>
        </div>

        <div v-if="authMode === 'site'" class="mig-grid" style="margin-top:var(--sp-3)">
          <label class="adv-field"><span class="adv-label">Usuario</span>
            <input class="svq-input" v-model="authUser" placeholder="usuario" /></label>
          <label class="adv-field"><span class="adv-label">Contraseña</span>
            <input class="svq-input" v-model="authPass" type="text"
              :placeholder="domain && domain.httpauth_user ? '(dejar vacío para no cambiarla)' : 'mín. 4 caracteres'" /></label>
        </div>

        <div v-if="authMode === 'folders'" class="auth-folders">
          <div v-for="(f, i) in authFolders" :key="i" class="auth-folder">
            <label class="adv-field"><span class="adv-label">Carpeta</span>
              <input class="svq-input mono" v-model="f.path" placeholder="/admin" /></label>
            <label class="adv-field"><span class="adv-label">Usuario</span>
              <input class="svq-input" v-model="f.user" placeholder="usuario" /></label>
            <label class="adv-field"><span class="adv-label">Contraseña</span>
              <input class="svq-input" v-model="f.password" type="text"
                     :placeholder="f.saved ? '(dejar vacío para no cambiarla)' : 'mín. 4 caracteres'" /></label>
            <BaseButton variant="ghost" size="sm" icon="trash" :aria-label="`Quitar ${f.path}`"
                        @click="authFolders.splice(i, 1)" />
          </div>
          <BaseButton variant="ghost" size="sm" icon="plus" @click="authFolders.push({ path: '', user: '', password: '', saved: false })">
            Añadir carpeta
          </BaseButton>
          <small class="dd-muted">Protege la carpeta y todo lo que hay dentro (<code>/admin</code> cubre
            <code>/admin/usuarios</code>, pero no <code>/administracion</code>).</small>
        </div>

        <div v-if="authError" class="adv-error"><i class="bi bi-exclamation-triangle"></i> {{ authError }}</div>
        <div class="adv-actions">
          <BaseButton variant="primary" icon="check2" :loading="authSaving" @click="saveHttpauth">Guardar y aplicar</BaseButton>
        </div>
      </BaseCard>

      <!-- ===== Protección contra hotlinking ===== -->
      <BaseCard v-show="tab === 'bots'" title="Protección contra hotlinking" icon="image">
        <template #actions>
          <StatusBadge :status="domain.hotlink_settings?.enabled ? 'active' : 'none'"
                       :label="domain.hotlink_settings?.enabled ? 'Activa' : 'Off'" />
        </template>
        <p class="dd-muted">
          Impide que otras webs muestren tus imágenes (o vídeos, PDFs…) enlazándolas directamente: se ven en su
          página pero gastan tu ancho de banda. Quien lo intente recibe un error <code>403</code>. Tu propia web,
          sus subdominios y sus alias siempre pueden, igual que quien entra directo o desde una app.
        </p>
        <label class="adv-switch"><input type="checkbox" v-model="hlForm.enabled" /> Activar la protección</label>
        <template v-if="hlForm.enabled">
          <div class="hl-types">
            <label v-for="t in hlTypes" :key="t.key" class="acc-mode" :class="{ on: hlForm.types.includes(t.key) }">
              <input type="checkbox" :value="t.key" v-model="hlForm.types" />
              <span><strong>{{ t.label }}</strong><small>{{ t.desc }}</small></span>
            </label>
          </div>
          <label class="adv-switch">
            <input type="checkbox" v-model="hlForm.allow_search" />
            Permitir buscadores y redes sociales (recomendado)
          </label>
          <p class="dd-muted acc-hint">Google Imágenes, Bing, y las miniaturas al compartir en WhatsApp, Facebook,
            X, LinkedIn… Si lo quitas, tus fotos dejan de salir en Google Imágenes.</p>
          <label class="adv-field" style="margin-top:var(--sp-3)">
            <span class="adv-label">Otras webs que sí pueden (una por línea)</span>
            <textarea class="svq-input mono" rows="3" v-model="hlAllowText"
                      placeholder="tienda-amiga.com&#10;mi-otro-dominio.es"></textarea>
            <small class="dd-muted">Incluye sus subdominios. Útil para una tienda o un blog tuyo con otro dominio.</small>
          </label>
        </template>
        <div v-if="hlError" class="adv-error"><i class="bi bi-exclamation-triangle"></i> {{ hlError }}</div>
        <div class="adv-actions">
          <BaseButton variant="primary" icon="check2" :loading="hlSaving" :disabled="!hlChanged" @click="saveHotlink">
            Guardar y aplicar
          </BaseButton>
        </div>
      </BaseCard>

      <BaseCard v-show="tab === 'bots'" title="Límite de peticiones por IP" icon="speedometer2">
        <template #actions>
          <StatusBadge :status="domain.rate_limit_enabled ? 'active' : 'none'"
                       :label="domain.rate_limit_enabled ? `${domain.rate_limit_rps || 10}/s` : 'Off'" />
        </template>
        <p class="dd-muted">
          Frena a una misma IP que hace demasiadas peticiones seguidas: bots que rastrean la web a lo bruto,
          scripts que prueban contraseñas o formularios, o un ataque que intenta saturar la web. Cuando una IP se pasa
          del ritmo, recibe un error <code>429</code> durante unos segundos; los visitantes normales no lo notan.
        </p>
        <ul class="dd-muted rl-tips">
          <li><strong>¿Cuándo activarlo?</strong> Si la web va lenta por tráfico raro, ves muchas visitas de la misma IP en
            Estadísticas o recibes ataques. Si todo va bien, no es necesario.</li>
          <li><strong>La ráfaga</strong> son las peticiones extra que se permiten de golpe: una página carga a la vez imágenes,
            CSS y JS, así que no la pongas muy baja o la web se verá a medias.</li>
          <li><strong>Ojo con las oficinas:</strong> muchas personas detrás de la misma IP (una empresa, un colegio) cuentan
            como una sola. Si el cliente es así, usa el perfil «Tienda o web con mucho tráfico».</li>
          <li>Para WordPress, la protección específica de <code>wp-login.php</code> y <code>xmlrpc.php</code> está en la
            pestaña WordPress.</li>
        </ul>
        <div class="rl-presets">
          <button v-for="p in rlPresets" :key="p.key" type="button" class="rl-preset"
                  :class="{ on: rlForm.enabled && rlForm.rps === p.rps && rlForm.burst === p.burst }"
                  @click="rlForm.enabled = true; rlForm.rps = p.rps; rlForm.burst = p.burst">
            <strong>{{ p.label }}</strong><span>{{ p.rps }} pet./s · ráfaga {{ p.burst }}</span><small>{{ p.desc }}</small>
          </button>
        </div>
        <label class="adv-switch"><input type="checkbox" v-model="rlForm.enabled" /> Limitar peticiones en este dominio</label>
        <div v-if="rlForm.enabled" class="rl-fields">
          <label>Peticiones por segundo por IP
            <input type="number" min="1" max="1000" class="svq-input" v-model.number="rlForm.rps" /></label>
          <label>Ráfaga tolerada
            <input type="number" min="0" max="1000" class="svq-input" v-model.number="rlForm.burst" /></label>
        </div>
        <div class="adv-actions">
          <BaseButton variant="primary" icon="check2" :loading="rlSaving" :disabled="!rlChanged" @click="saveRateLimit">Guardar y aplicar</BaseButton>
        </div>
      </BaseCard>

      <BaseCard v-show="tab === 'bots'" title="Bloqueo de Bots" icon="robot">
        <p class="text-muted small mb-4">
          Bloquea user-agents maliciosos específicamente para este dominio (HTTP 444).
          Los bots bloqueados globalmente en Seguridad → Bad Bots también aplican.
        </p>
        <div v-if="botsLoading" class="text-center py-3">
          <span class="spinner-border spinner-border-sm"></span>
        </div>
        <div v-else style="display:flex;flex-direction:column;gap:1.5rem">
          <!-- Bots conocidos -->
          <div>
            <h6 style="font-size:.95rem;font-weight:600;margin-bottom:1rem;color:var(--text-secondary)">Bots conocidos</h6>
            <div style="display:grid;grid-template-columns:repeat(auto-fill,minmax(320px,1fr));gap:1rem">
              <div v-for="bot in domainKnownBots" :key="bot.id"
                   style="padding:1rem;border-radius:var(--radius-md);border:1px solid var(--border);background:var(--surface-2);transition:all .15s;cursor:pointer"
                   :class="{ 'bot-card-active': bot.enabled && !bot.globalBlocked, 'bot-card-global': bot.globalBlocked }"
                   @click="toggleBotEnabled(bot)">
                <div style="display:flex;align-items:flex-start;gap:.75rem">
                  <input class="form-check-input" type="checkbox" style="margin-top:.2rem;flex-shrink:0"
                         :id="'dbot-'+domain.id+'-'+bot.id"
                         :checked="bot.enabled"
                         @click.stop="toggleBotEnabled(bot)"
                         :disabled="bot.globalBlocked" />
                  <div style="flex:1;min-width:0">
                    <div style="display:flex;align-items:center;gap:.5rem;margin-bottom:.25rem">
                      <label :for="'dbot-'+domain.id+'-'+bot.id"
                             style="font-weight:600;font-size:.95rem;cursor:pointer;margin:0"
                             :class="bot.globalBlocked ? 'text-muted' : ''">
                        {{ bot.label }}
                      </label>
                      <span v-if="bot.globalBlocked" style="font-size:.7rem;padding:.2rem .4rem;border-radius:var(--radius-sm);background:var(--text-muted);color:var(--surface);font-weight:500">global</span>
                      <span v-else-if="bot.enabled" style="font-size:.7rem;padding:.2rem .4rem;border-radius:var(--radius-sm);background:var(--danger);color:#fff;font-weight:500">bloqueado</span>
                    </div>
                    <p style="font-size:.8rem;color:var(--text-muted);margin:0 0 .5rem 0">{{ bot.description }}</p>
                    <code style="font-size:.75rem;color:var(--text-muted);background:var(--surface-3);padding:.25rem .4rem;border-radius:.25rem;display:block;word-break:break-all">~*{{ bot.pattern }}</code>
                  </div>
                </div>
              </div>
            </div>
          </div>

          <!-- Patrones personalizados -->
          <div>
            <h6 style="font-size:.95rem;font-weight:600;margin-bottom:1rem;color:var(--text-secondary)">Patrones personalizados</h6>
            <div style="display:flex;flex-direction:column;gap:.5rem;max-width:100%">
              <div v-for="(p, i) in domainCustomBots" :key="i"
                   style="display:flex;gap:.5rem;align-items:center">
                <span style="font-family:var(--font-mono);font-size:.85rem;color:var(--text-muted);flex-shrink:0">~*</span>
                <input v-model="domainCustomBots[i]" type="text"
                       style="flex:1;padding:.5rem .75rem;border:1px solid var(--border);border-radius:var(--radius-sm);font-family:var(--font-mono);font-size:.85rem;background:var(--surface);color:var(--text)"
                       placeholder="patron-bot" />
                <button type="button" class="bot-btn-delete"
                        @click="domainCustomBots.splice(i, 1)">
                  <i class="bi bi-trash" style="font-size:.9rem"></i>
                </button>
              </div>
              <button type="button" class="bot-btn-add"
                      @click="domainCustomBots.push('')">
                <i class="bi bi-plus" style="margin-right:.3rem"></i>Añadir patrón
              </button>
            </div>
          </div>

          <!-- Botón guardar -->
          <BaseButton variant="primary" size="sm" icon="save" :loading="botsSaving"
                      @click="saveDomainBots"
                      style="align-self:flex-start">
            Guardar y aplicar
          </BaseButton>
        </div>
      </BaseCard>

      <!-- ===== Estadísticas (GoAccess) ===== -->
      <BaseCard v-show="tab === 'stats'" title="Estadísticas de visitas" icon="bar-chart">
        <template #actions>
          <BaseButton variant="ghost" size="sm" icon="arrow-clockwise" :loading="statsLoading" @click="loadStats">Actualizar</BaseButton>
        </template>
        <p class="dd-muted">Informe de tráfico de este dominio (GoAccess), generado al momento desde su registro de accesos.</p>
        <div v-if="statsLoading" class="stats-state"><span class="spinner"></span> Generando informe…</div>
        <div v-else-if="statsError" class="stats-state stats-state--err"><i class="bi bi-exclamation-triangle"></i> {{ statsError }}</div>
        <!-- El informe va por BLOB URL (src), no srcdoc: el iframe tiene location
             propia y el menú de GoAccess (window.location.hash) funciona dentro
             sin navegar el panel. sandbox SIN allow-top-navigation: sus enlaces
             no pueden sacar al usuario ni cargar el panel dentro del marco. -->
        <iframe v-else-if="statsUrl" :src="statsUrl" class="stats-frame"
                sandbox="allow-scripts allow-same-origin" title="Estadísticas"></iframe>
        <div v-else class="stats-state">
          <BaseButton variant="primary" icon="bar-chart" @click="loadStats">Ver estadísticas</BaseButton>
        </div>
      </BaseCard>

      <!-- ===== Consumo de CPU/RAM (pool PHP-FPM del dominio) ===== -->
      <BaseCard v-show="tab === 'resources'" title="Consumo de CPU y RAM" icon="speedometer2">
        <template #actions>
          <div class="res-range">
            <button v-for="r in ['24h','7d','30d']" :key="r" class="res-range__btn"
                    :class="{ 'res-range__btn--active': resRange === r }" @click="setResRange(r)">{{ r }}</button>
          </div>
        </template>
        <p class="dd-muted">
          Lo que gasta la web en PHP (su pool PHP-FPM propio). No incluye la base de datos ni el
          servidor web, que son compartidos. La CPU va en % del servidor.
        </p>
        <div v-if="resLoading && !res" class="svq-skeleton" style="height:200px"></div>
        <div v-else-if="resError" class="stats-state stats-state--err"><i class="bi bi-exclamation-triangle"></i> {{ resError }}</div>
        <template v-else-if="res">
          <div v-if="res.summary.hits" class="res-alert">
            <i class="bi bi-exclamation-triangle-fill"></i>
            <span>
              La web se quedó sin procesos PHP libres <strong>{{ res.summary.hits }}</strong>
              {{ res.summary.hits === 1 ? 'vez' : 'veces' }} en este periodo: las visitas esperaron en cola.
              Sube el perfil de recursos en <a href="#" @click.prevent="tab = 'php'">PHP</a>
              (ahora «{{ res.pool.preset }}», máx. {{ res.pool.max_children }} procesos).
            </span>
          </div>
          <div class="res-stats">
            <div class="res-stat">
              <span>Ahora</span>
              <strong>{{ res.live.cpu_percent.toFixed(1) }}% · {{ fmtResMB(res.live.mem_mb) }}</strong>
              <small>{{ res.live.procs }} {{ res.live.procs === 1 ? 'proceso' : 'procesos' }} PHP</small>
            </div>
            <div class="res-stat">
              <span>CPU media / pico</span>
              <strong>{{ res.summary.cpu_avg.toFixed(1) }}% / {{ res.summary.cpu_peak.toFixed(1) }}%</strong>
              <small>{{ fmtCpuTime(res.summary.cpu_seconds) }} de CPU en {{ resRange }}</small>
            </div>
            <div class="res-stat">
              <span>RAM media / pico</span>
              <strong>{{ fmtResMB(res.summary.mem_avg) }} / {{ fmtResMB(res.summary.mem_peak) }}</strong>
              <small>hasta {{ res.summary.procs_peak }} procesos a la vez</small>
            </div>
            <div class="res-stat">
              <span>Saturaciones</span>
              <strong :class="{ 'res-warn': res.summary.hits }">{{ res.summary.hits }}</strong>
              <small>límite: {{ res.pool.max_children }} procesos ({{ res.pool.preset }})</small>
            </div>
          </div>
          <div v-if="!resHasData" class="stats-state">
            <i class="bi bi-moon"></i> Sin actividad de PHP en este periodo. Se mide cada 10 s y se guarda cada 5 min.
          </div>
          <div v-else class="res-charts">
            <MetricChart title="CPU" unit="% del servidor" :series="resCpu" :format="v => v.toFixed(1) + '%'" />
            <MetricChart title="RAM" unit="media" color="#8b5cf6" :series="resMem" :format="fmtResMB" />
          </div>
        </template>
      </BaseCard>

      <!-- ===== Git deploy ===== -->
      <BaseCard v-show="tab === 'git'" title="Despliegue Git" icon="git">
        <template #actions v-if="git && git.enabled">
          <BaseButton size="sm" variant="primary" :loading="gitDeploying" @click="doDeploy">
            <i class="bi bi-arrow-repeat"></i> Actualizar ahora
          </BaseButton>
        </template>

        <div v-if="gitLoading" class="svq-skeleton" style="height:160px"></div>

        <!-- No activo: formulario de alta -->
        <template v-else-if="git && !git.enabled">
          <p class="dd-muted" style="margin-bottom:var(--sp-4)">
            Despliega tu sitio directamente desde un repositorio Git (GitHub/GitLab).
            Cada despliegue crea una <strong>release</strong> nueva; puedes volver a una
            anterior con un clic. Requiere que <code>public_html</code> esté vacío.
          </p>

          <div class="dd-field">
            <label>URL del repositorio</label>
            <input class="form-control mono" v-model="gitForm.repo_url"
                   placeholder="https://github.com/usuario/repo.git  o  git@github.com:usuario/repo.git">
          </div>
          <div class="row g-3">
            <div class="col-md-4 dd-field">
              <label>Rama</label>
              <input class="form-control mono" v-model="gitForm.branch" placeholder="main">
            </div>
            <div class="col-md-4 dd-field">
              <label>Proveedor</label>
              <select class="form-select" v-model="gitForm.provider">
                <option value="github">GitHub</option>
                <option value="gitlab">GitLab</option>
                <option value="generic">Otro</option>
              </select>
            </div>
            <div class="col-md-4 dd-field">
              <label>Releases a conservar</label>
              <input type="number" min="1" max="30" class="form-control" v-model.number="gitForm.keep_releases">
            </div>
          </div>
          <div class="dd-field">
            <label>Comandos de build (opcional, uno por línea)</label>
            <textarea class="form-control mono" rows="3" v-model="gitForm.build_commands"
                      placeholder="composer install --no-dev --optimize-autoloader&#10;npm ci && npm run build"></textarea>
            <small class="dd-muted">Se ejecutan tras cada despliegue, como tu usuario, dentro de la release.</small>
          </div>
          <div class="dd-field">
            <label>Carpetas persistentes (opcional, una por línea)</label>
            <textarea class="form-control mono" rows="2" v-model="gitForm.shared_paths"
                      placeholder="storage&#10;public/uploads"></textarea>
            <small class="dd-muted">
              Cada despliegue es una carpeta nueva con lo que hay en el repositorio. Lo que tu web escribe en producción
              (el <code>storage</code> de Laravel, subidas de usuarios, una base SQLite…) pon aquí su carpeta para que se
              conserve entre despliegues. El <code>.env</code> ya se conserva solo.
            </small>
          </div>

          <!-- Deploy key para repos privados -->
          <div class="border rounded p-3 mt-3" style="background:var(--surface-inset)">
            <div class="d-flex justify-content-between align-items-center mb-2">
              <strong><i class="bi bi-key me-1"></i>Repositorio privado (deploy key SSH)</strong>
              <BaseButton size="sm" variant="ghost" :loading="gitKeyGen" @click="genKey">Generar clave</BaseButton>
            </div>
            <p class="dd-muted mb-2" style="font-size:.85rem">
              Si tu repo es privado, genera la clave y añádela como <em>Deploy Key</em> en GitHub/GitLab,
              luego usa la URL <code>git@…</code>.
            </p>
            <textarea v-if="git.deploy_key_pub" class="form-control mono" rows="2" readonly :value="git.deploy_key_pub"></textarea>
          </div>

          <div class="mt-4">
            <BaseButton variant="primary" :loading="gitSaving" @click="doSetup">
              <i class="bi bi-cloud-download"></i> Activar y desplegar
            </BaseButton>
          </div>
        </template>

        <!-- Activo: estado + releases + webhook -->
        <template v-else-if="git">
          <div class="dd-kv">
            <div><span class="dd-muted">Repositorio</span><div class="mono">{{ git.repo_url }}</div></div>
            <div><span class="dd-muted">Rama</span><div class="mono">{{ git.branch }}</div></div>
            <div><span class="dd-muted">Release activa</span><div class="mono">{{ git.active_release || '—' }}</div></div>
            <div v-if="git.last_deployment"><span class="dd-muted">Último commit</span>
              <div class="mono">{{ (git.last_deployment.commit_sha || '').slice(0,7) }} — {{ git.last_deployment.commit_msg }}</div>
            </div>
          </div>

          <!-- Ajustes del despliegue (se aplican en el siguiente despliegue) -->
          <details class="border rounded p-3 mt-3" style="background:var(--surface-inset)">
            <summary style="cursor:pointer"><strong><i class="bi bi-sliders me-1"></i>Ajustes del despliegue</strong></summary>
            <div class="dd-field" style="margin-top:.75rem">
              <label>Comandos de build (uno por línea)</label>
              <textarea class="form-control mono" rows="3" v-model="gitForm.build_commands"
                        placeholder="composer install --no-dev --optimize-autoloader"></textarea>
            </div>
            <div class="dd-field">
              <label>Carpetas persistentes (una por línea)</label>
              <textarea class="form-control mono" rows="2" v-model="gitForm.shared_paths" placeholder="storage&#10;public/uploads"></textarea>
              <small class="dd-muted">
                Se conservan entre despliegues (viven fuera de las releases y se enlazan en cada una): el <code>storage</code>
                de Laravel, subidas de usuarios, una base SQLite… La primera vez, lo que traiga el repositorio en esa ruta
                pasa a ser su contenido inicial. El <code>.env</code> ya se conserva solo.
              </small>
            </div>
            <div class="dd-field" style="max-width:14rem">
              <label>Releases a conservar</label>
              <input type="number" min="1" max="30" class="form-control" v-model.number="gitForm.keep_releases">
            </div>
            <BaseButton size="sm" variant="primary" :loading="gitSaving" @click="saveGitSettings">Guardar ajustes</BaseButton>
          </details>

          <!-- Webhook -->
          <div class="border rounded p-3 mt-3" style="background:var(--surface-inset)">
            <strong><i class="bi bi-broadcast me-1"></i>Auto-deploy por Webhook</strong>
            <p class="dd-muted mb-2" style="font-size:.85rem">
              Añade esta URL en los Webhooks de tu repo (content-type JSON, secret = el token del final de la URL).
              Cada push a <code>{{ git.branch }}</code> desplegará automáticamente.
            </p>
            <div class="d-flex gap-2">
              <input class="form-control mono" readonly :value="gitWebhookUrl">
              <BaseButton size="sm" variant="ghost" @click="copyText(gitWebhookUrl)"><i class="bi bi-clipboard"></i></BaseButton>
            </div>
          </div>

          <!-- Releases -->
          <h6 class="mt-4 mb-2"><i class="bi bi-clock-history me-1"></i>Releases</h6>
          <table class="table table-sm align-middle">
            <thead><tr><th>Release</th><th>Estado</th><th class="text-end">Acción</th></tr></thead>
            <tbody>
              <tr v-for="r in git.releases" :key="r">
                <td class="mono">{{ r }}</td>
                <td><StatusBadge v-if="git.active_release === r" status="success" text="Activa" /><span v-else class="dd-muted">—</span></td>
                <td class="text-end">
                  <BaseButton v-if="git.active_release !== r" size="sm" variant="ghost"
                              :loading="gitRolling === r" @click="doRollback(r)">Rollback</BaseButton>
                </td>
              </tr>
              <tr v-if="!git.releases || !git.releases.length"><td colspan="3" class="dd-muted">Sin releases todavía.</td></tr>
            </tbody>
          </table>

          <!-- Historial -->
          <h6 class="mt-4 mb-2"><i class="bi bi-journal-text me-1"></i>Historial de despliegues</h6>
          <table class="table table-sm align-middle">
            <thead><tr><th>Fecha</th><th>Commit</th><th>Origen</th><th>Estado</th></tr></thead>
            <tbody>
              <tr v-for="d in gitDeployments" :key="d.id">
                <td>{{ formatDateTime(d.created_at) }}</td>
                <td class="mono">{{ (d.commit_sha || '').slice(0,7) || '—' }} {{ d.commit_msg }}</td>
                <td>{{ d.trigger }}</td>
                <td><StatusBadge :status="d.status === 'success' ? 'success' : 'danger'" :text="d.status" /></td>
              </tr>
              <tr v-if="!gitDeployments.length"><td colspan="4" class="dd-muted">Sin despliegues.</td></tr>
            </tbody>
          </table>

          <div class="mt-3">
            <BaseButton variant="ghost" size="sm" @click="doDisableGit">
              <i class="bi bi-x-circle"></i> Desactivar despliegue Git
            </BaseButton>
          </div>
        </template>
      </BaseCard>

      <!-- ===== Avanzado: redirección y raíz de documentos ===== -->
      <BaseCard v-show="tab === 'advanced'" title="Redirección y raíz de documentos" icon="signpost-split">
        <label class="adv-switch"><input type="checkbox" v-model="redirForm.enabled" /> Redirigir este dominio a otra web (301 permanente)</label>
        <div v-if="redirForm.enabled" class="adv-field">
          <input class="svq-input" type="url" v-model="redirForm.url" placeholder="https://otro-dominio.com" />
          <small class="dd-muted">El dominio responderá con un 301 a esta URL en todas sus rutas (útil al cambiar de dominio:
            buscadores y enlaces antiguos pasan al nuevo). La web de este dominio deja de servirse mientras esté activa.</small>
        </div>
        <div v-else class="adv-field">
          <label class="adv-label"><i class="bi bi-folder2-open"></i> Raíz de documentos personalizada <span class="dd-muted">(opcional)</span></label>
          <input class="svq-input mono" type="text" v-model="redirForm.docroot"
                 :placeholder="`/home/usuario/web/${domain.domain_name}/app/public`" />
          <small class="dd-muted">Carpeta desde la que se sirve la web, en ruta absoluta. Vacío = la normal,
            <code>{{ domain.public_html }}</code>. Solo hace falta si la aplicación se sirve desde una subcarpeta propia
            (si es Laravel, Symfony o similar, es mejor aplicar su plantilla).</small>
        </div>
        <div v-if="redirError" class="adv-error"><i class="bi bi-exclamation-triangle"></i> {{ redirError }}</div>
        <div class="adv-actions">
          <BaseButton variant="primary" icon="check2" :loading="redirSaving" :disabled="!redirChanged" @click="saveRedirect">Guardar y aplicar</BaseButton>
        </div>
      </BaseCard>

      <!-- ===== Avanzado: plantilla web ===== -->
      <BaseCard v-show="tab === 'advanced'" title="Plantilla web" icon="layout-text-window-reverse">
        <p class="dd-muted">
          Ajustes recomendados para la aplicación del dominio (reglas de nginx, PHP y caché).
          Se valida antes de aplicar; si algo falla, se restaura la configuración anterior y el sitio sigue intacto.
        </p>
        <p class="dd-muted" style="margin-top:0">
          Plantilla actual: <strong>{{ domain.applied_template_name || 'ninguna (configuración por defecto)' }}</strong>
        </p>
        <div class="adv-field">
          <select class="svq-input" v-model="tplSelected" :disabled="tplApplying">
            <option :value="null">— Elige una plantilla —</option>
            <optgroup v-for="cat in templateCategories" :key="cat.key" :label="cat.label">
              <option v-for="t in templates.filter(x => x.category === cat.key && x.is_active !== false)"
                      :key="t.id" :value="t.id">{{ t.name }}</option>
            </optgroup>
          </select>
        </div>
        <div v-if="tplPreview" class="adv-examples" style="margin-top:.5rem">
          <div class="adv-example">
            <div class="adv-example__head"><span class="adv-example__title">{{ tplPreview.name }}</span></div>
            <p class="dd-muted" style="margin:.25rem 0 .5rem">{{ tplPreview.description }}</p>
            <div style="display:flex;flex-wrap:wrap;gap:.4rem">
              <StatusBadge v-if="tplPreview.fastcgi_cache_default" status="warning" label="Activa la caché de página" />
              <StatusBadge v-if="tplPreview.nginx_extra" status="info" label="Reglas de nginx" />
              <StatusBadge v-if="tplPreview.docroot_subdir" status="info" :label="`Raíz web: ${tplPreview.docroot_subdir}/`" />
              <StatusBadge v-for="(v, k) in tplPhp" :key="k" status="neutral" :label="`${k}: ${v}`" />
            </div>
          </div>
        </div>
        <div v-if="tplError" class="adv-error"><i class="bi bi-exclamation-triangle"></i> {{ tplError }}</div>
        <div class="adv-actions">
          <BaseButton variant="primary" icon="check2" :loading="tplApplying"
                      :disabled="!tplSelected || tplSelected === domain.applied_template_id"
                      @click="applyTemplate">Aplicar plantilla</BaseButton>
          <small class="dd-muted">Se ejecuta <code>nginx -t</code> / <code>apachectl configtest</code> antes de recargar.</small>
        </div>
      </BaseCard>

      <!-- ===== Avanzado: directivas nginx/apache personalizadas ===== -->
      <BaseCard v-show="tab === 'advanced'" title="Directivas personalizadas" icon="sliders">
        <p class="dd-muted">
          Reglas extra que se inyectan <strong>dentro</strong> del bloque del dominio (además de la plantilla).
          No incluyas <code>server {'{'}</code> ni <code>&lt;VirtualHost&gt;</code>: pega solo directivas
          (p. ej. <code>location</code>, <code>add_header</code>, <code>rewrite</code>…). Se valida antes de aplicar;
          si hay un error, se descarta y el sitio sigue intacto.
        </p>
        <div v-if="!canEditAdv" class="adv-error" style="background:var(--surface-2,transparent)">
          <i class="bi bi-lock"></i> Solo el administrador del servidor puede modificar estas directivas
          (dan acceso directo a la configuración del servidor web). Si necesitas una regla, pídesela.
        </div>

        <div class="adv-field">
          <label class="adv-label"><i class="bi bi-hdd-network"></i> Nginx</label>
          <textarea class="svq-input mono adv-textarea" rows="10" v-model="advNginx" :readonly="!canEditAdv"
            placeholder="location /healthz { return 200 'ok'; }"></textarea>
          <button v-if="canEditAdv" type="button" class="adv-toggle" @click="showNginxEx = !showNginxEx">
            <i class="bi" :class="showNginxEx ? 'bi-chevron-down' : 'bi-chevron-right'"></i>
            Ver ejemplos de reglas Nginx
          </button>
          <div v-if="showNginxEx" class="adv-examples">
            <div v-for="(ex,i) in nginxExamples" :key="'nx'+i" class="adv-example">
              <div class="adv-example__head">
                <span class="adv-example__title">{{ ex.title }}</span>
                <button type="button" class="adv-example__btn" @click="insertExample('nginx', ex.code)">
                  <i class="bi bi-plus-lg"></i> Insertar
                </button>
              </div>
              <pre class="adv-example__code mono">{{ ex.code }}</pre>
            </div>
          </div>
        </div>

        <div v-if="showApacheField" class="adv-field">
          <label class="adv-label"><i class="bi bi-feather"></i> Apache <span class="dd-muted">(solo si el dominio usa Apache+Nginx)</span></label>
          <textarea class="svq-input mono adv-textarea" rows="8" v-model="advApache" :readonly="!canEditAdv"
            placeholder="Header set X-Mi-Cabecera 'valor'"></textarea>
          <button v-if="canEditAdv" type="button" class="adv-toggle" @click="showApacheEx = !showApacheEx">
            <i class="bi" :class="showApacheEx ? 'bi-chevron-down' : 'bi-chevron-right'"></i>
            Ver ejemplos de reglas Apache
          </button>
          <div v-if="showApacheEx" class="adv-examples">
            <div v-for="(ex,i) in apacheExamples" :key="'ap'+i" class="adv-example">
              <div class="adv-example__head">
                <span class="adv-example__title">{{ ex.title }}</span>
                <button type="button" class="adv-example__btn" @click="insertExample('apache', ex.code)">
                  <i class="bi bi-plus-lg"></i> Insertar
                </button>
              </div>
              <pre class="adv-example__code mono">{{ ex.code }}</pre>
            </div>
          </div>
        </div>

        <div v-if="advError" class="adv-error"><i class="bi bi-exclamation-triangle"></i> {{ advError }}</div>

        <div v-if="canEditAdv" class="adv-actions">
          <BaseButton variant="primary" icon="check2" :loading="advSaving" @click="saveCustomConfig">Guardar y aplicar</BaseButton>
          <small class="dd-muted">Se ejecuta <code>nginx -t</code> / <code>apachectl configtest</code> antes de recargar.</small>
        </div>
      </BaseCard>

      <!-- ===== Logs ===== -->
      <BaseCard v-show="tab === 'logs'" title="Registros" icon="journal-text" flush>
        <template #actions>
          <div class="logs-controls">
            <div class="seg">
              <button :class="{active: logTab==='access'}" @click="switchLog('access')">access</button>
              <button :class="{active: logTab==='error'}" @click="switchLog('error')">error</button>
            </div>
            <select class="svq-select svq-select--sm" v-model.number="logLines" @change="loadLogs">
              <option :value="50">50</option><option :value="200">200</option><option :value="500">500</option><option :value="2000">2000</option>
            </select>
            <button class="icon-act" @click="loadLogs" title="Refrescar"><i class="bi bi-arrow-clockwise"></i></button>
          </div>
        </template>
        <div class="logs-body">
          <div v-if="logsLoading" class="svq-skeleton" style="height:200px;margin:var(--sp-4)"></div>
          <div v-else-if="!logsData.exists" class="dd-muted" style="padding:var(--sp-5)">
            {{ logsData.message || 'Sin datos.' }}
            <div class="mono dd-muted" style="margin-top:6px">{{ logsData.path }}</div>
          </div>
          <template v-else>
            <div class="logs-search-bar">
              <i class="bi bi-search logs-search-icon"></i>
              <input
                class="logs-search-input"
                v-model="logSearch"
                placeholder="Filtrar líneas… (IP, ruta, código, texto)"
                spellcheck="false"
              />
              <span v-if="logSearch" class="logs-match-count">
                {{ filteredLogLines.length }} / {{ logsData.lines.length }}
              </span>
              <button v-if="logSearch" class="logs-search-clear" @click="logSearch = ''" title="Limpiar">
                <i class="bi bi-x"></i>
              </button>
            </div>
            <div class="logs-meta mono">{{ logsData.path }} — {{ logsData.count }} líneas</div>
            <div class="logs-pre">
              <div
                v-for="(line, i) in filteredLogLines"
                :key="i"
                class="log-line"
                :class="logLineClass(line)"
                v-html="highlightLog(line)"
              ></div>
              <div v-if="filteredLogLines.length === 0" class="dd-muted" style="padding:var(--sp-4)">
                Sin resultados para <strong>{{ logSearch }}</strong>
              </div>
            </div>
          </template>
        </div>
      </BaseCard>
    </template>

    <BaseCard v-else>
      <EmptyState icon="exclamation-triangle" title="Dominio no encontrado" description="No se pudo cargar este dominio.">
        <BaseButton tag="router-link" v-bind="{ to: '/domains' }" variant="primary">Volver a dominios</BaseButton>
      </EmptyState>
    </BaseCard>
  </div>
</template>

<script>
import { ref, computed, onMounted, onBeforeUnmount, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { useMainStore } from '../stores/useMainStore'
import api from '../services/api'
import { formatDate as fmtDate, formatDateTime } from '../utils/datetime'
import { TEMPLATE_CATEGORIES, parseTemplatePhp } from '../utils/templates'
import BaseCard from '../components/ui/BaseCard.vue'
import BaseButton from '../components/ui/BaseButton.vue'
import BaseTabs from '../components/ui/BaseTabs.vue'
import StatusBadge from '../components/ui/StatusBadge.vue'
import EmptyState from '../components/ui/EmptyState.vue'
import SSLManager from '../components/SSLManager.vue'
import IPv6Manager from '../components/IPv6Manager.vue'
import WpManager from '../components/WpManager.vue'
import ComposerManager from '../components/ComposerManager.vue'
import LaravelManager from '../components/LaravelManager.vue'
import AppManager from '../components/AppManager.vue'
import MetricChart from '../components/ui/MetricChart.vue'
import CountryPicker from '../components/CountryPicker.vue'

export default {
  name: 'DomainDetail',
  components: { BaseCard, BaseButton, BaseTabs, StatusBadge, EmptyState, SSLManager, IPv6Manager, WpManager, ComposerManager, LaravelManager, AppManager, MetricChart, CountryPicker },
  setup() {
    const route = useRoute()
    const router = useRouter()
    const store = useMainStore()

    const domainId = computed(() => parseInt(route.params.id))
    const domain = ref(null)
    const loading = ref(true)
    // ?tab=… abre directamente esa pestaña (p. ej. al crear un dominio de tipo Aplicación)
    const tab = ref(typeof route.query.tab === 'string' && route.query.tab ? route.query.tab : 'overview')
    const phpVersions = ref([])
    const deprecatedPhp = ref([])   // versiones PHP EOL (sin soporte oficial)

    const _allTabs = [
      { key: 'overview', label: 'Resumen', icon: 'grid-1x2' },
      { key: 'ssl',      label: 'SSL',     icon: 'shield-lock' },
      { key: 'aliases',  label: 'Alias',   icon: 'link-45deg' },
      { key: 'php',      label: 'PHP',     icon: 'filetype-php' },
      { key: 'ipv6',     label: 'Red',     icon: 'hdd-network' },
      { key: 'bots',     label: 'Protección', icon: 'shield-check' },
      { key: 'stats',    label: 'Estadísticas', icon: 'bar-chart' },
      { key: 'resources', label: 'Consumo', icon: 'speedometer2' },
      { key: 'git',     label: 'Git',     icon: 'git' },
      { key: 'composer', label: 'Composer',icon: 'box-seam' },
      { key: 'advanced', label: 'Avanzado',icon: 'sliders' },
      { key: 'logs',     label: 'Logs',    icon: 'journal-text' },
    ]
    // Un dominio solo-correo/DNS no tiene web: solo mostramos el Resumen (las
    // pestañas SSL/PHP/cache/bots/stats/git/logs no aplican). El correo y el DNS
    // se gestionan en sus propias vistas (Correo / DNS).
    const tabList = computed(() => {
      if (domain.value?.mail_dns_only) return _allTabs.filter(t => t.key === 'overview')
      const tabs = [..._allTabs]
      // Pestaña WordPress (WP Toolkit) SOLO si hay WP instalado. Va en pestaña
      // propia y no en el resumen: su info la da wp-cli (lento, ~2s/llamada), así
      // que solo se carga al abrir la pestaña, no al entrar al dominio.
      if (detectedApp.value?.app === 'wordpress') {
        tabs.splice(1, 0, { key: 'wp', label: 'WordPress', icon: 'wordpress' })
      } else if (detectedApp.value?.app === 'laravel') {
        tabs.splice(1, 0, { key: 'laravel', label: 'Laravel', icon: 'box-seam' })
      }
      // Pestaña Aplicación: si el dominio ya lo es, la ve siempre su dueño. Para
      // convertirlo: el admin siempre; los clientes, si está activado en Ajustes
      // (feature "apps"; el plan lo comprueba el servidor y lo explica la pestaña).
      let isApp = false
      try { isApp = !!JSON.parse(domain.value?.app_config || '{}').enabled } catch (e) { isApp = false }
      if (isApp) tabs.splice(1, 0, { key: 'application', label: 'Aplicación', icon: 'cpu' })
      else if (store.currentUser?.is_admin || store.features?.apps === true) {
        const i = tabs.findIndex(t => t.key === 'advanced')
        tabs.splice(i < 0 ? tabs.length : i, 0, { key: 'application', label: 'Aplicación', icon: 'cpu' })
      }
      return tabs
    })

    const formatMB = (mb) => {
      if (!mb) return '0 MB'
      if (mb >= 1024) return (mb / 1024).toFixed(mb % 1024 === 0 ? 0 : 1) + ' GB'
      return mb + ' MB'
    }
    const formatDate = fmtDate

    // ── Directivas personalizadas (tab Avanzado) ──
    const advNginx  = ref('')
    const advApache = ref('')
    // Sin Apache instalado el campo no sirve; se deja visible si ya tiene reglas
    const showMailLink = computed(() => store.hasFeature('mail'))
    const showApacheField = computed(() => store.hasFeature('apache') || !!advApache.value)
    const advSaving = ref(false)
    // Directivas libres en el vhost = acceso a la config del servidor web (alias a
    // carpetas ajenas, logs a programa en Apache → root). Solo admin.
    const canEditAdv = computed(() => !!store.currentUser?.is_admin)
    const advError  = ref('')
    const showNginxEx = ref(false)
    const showApacheEx = ref(false)

    // Ejemplos reales de reglas que el cliente/admin puede pegar. Se inyectan
    // DENTRO del server{} (nginx) / VirtualHost (apache) del dominio.
    const nginxExamples = [
      { title: 'Cabeceras de seguridad', code:
`add_header X-Frame-Options "SAMEORIGIN" always;
add_header X-Content-Type-Options "nosniff" always;
add_header Referrer-Policy "strict-origin-when-cross-origin" always;` },
      { title: 'Redirigir una ruta a otra (301)', code:
`location = /vieja-url {
    return 301 /nueva-url;
}` },
      { title: 'Bloquear acceso a una carpeta', code:
`location ^~ /privado/ {
    deny all;
    return 403;
}` },
      { title: 'Cachear estáticos 30 días', code:
`location ~* \\.(jpg|jpeg|png|gif|ico|css|js|woff2|svg)$ {
    expires 30d;
    add_header Cache-Control "public, immutable";
    access_log off;
}` },
      { title: 'Denegar ficheros sensibles', code:
`location ~* \\.(env|sql|bak|log|ini)$ {
    deny all;
}` },
      { title: 'Permitir subidas grandes (cliente concreto)', code:
`client_max_body_size 512m;` },
      { title: 'Proteger /wp-admin por IP', code:
`location ^~ /wp-admin/ {
    allow 1.2.3.4;      # tu IP
    deny all;
    try_files $uri $uri/ /index.php?$args;
}` },
      { title: 'Página de mantenimiento', code:
`location / {
    return 503;
}
error_page 503 @maintenance;
location @maintenance {
    return 200 "Sitio en mantenimiento, vuelve pronto.";
    add_header Content-Type text/plain;
}` },
    ]
    const apacheExamples = [
      { title: 'Cabecera personalizada', code:
`Header set X-Mi-Cabecera "valor"` },
      { title: 'Redirección 301', code:
`Redirect 301 /vieja-url /nueva-url` },
      { title: 'Proteger carpeta con contraseña', code:
`<Directory "/home/usuario/web/dominio/public_html/privado">
    AuthType Basic
    AuthName "Zona restringida"
    AuthUserFile /home/usuario/.htpasswd
    Require valid-user
</Directory>` },
      { title: 'Bloquear acceso a una carpeta', code:
`<Directory "/home/usuario/web/dominio/public_html/privado">
    Require all denied
</Directory>` },
      { title: 'Forzar tipo MIME', code:
`AddType application/wasm .wasm` },
      { title: 'Cachear estáticos (mod_expires)', code:
`<IfModule mod_expires.c>
    ExpiresActive On
    ExpiresByType image/jpeg "access plus 30 days"
    ExpiresByType text/css "access plus 30 days"
    ExpiresByType application/javascript "access plus 30 days"
</IfModule>` },
    ]
    const insertExample = (which, code) => {
      const ref_ = which === 'nginx' ? advNginx : advApache
      ref_.value = (ref_.value.trimEnd() + (ref_.value.trim() ? '\n\n' : '') + code + '\n')
    }
    // ── Protección con contraseña (httpauth) ──
    const authEnabled = ref(false)
    const authMode = ref('off')          // off | site | folders
    const authFolders = ref([])          // [{path, user, password, saved}]
    const authModes = [
      { key: 'off',     label: 'Desactivada', desc: 'Sin contraseña' },
      { key: 'site',    label: 'Toda la web', desc: 'Webs en pruebas o privadas' },
      { key: 'folders', label: 'Solo estas carpetas', desc: 'Una zona privada; el resto, abierto' },
    ]
    const authUser = ref('')
    const authPass = ref('')
    const authSaving = ref(false)
    const authError = ref('')

    // ── Estadísticas (GoAccess) ──
    // El informe se sirve como BLOB URL (no srcdoc): así el iframe tiene una
    // location propia y el menú lateral de GoAccess (que usa window.location.hash)
    // funciona DENTRO del iframe sin navegar el panel padre. Con srcdoc, el hash
    // resolvía contra el documento del panel y cargaba la web dentro del marco.
    const statsUrl = ref('')
    const statsLoading = ref(false)
    const statsError = ref('')
    const _revokeStatsUrl = () => {
      if (statsUrl.value) { URL.revokeObjectURL(statsUrl.value); statsUrl.value = '' }
    }
    const loadStats = async () => {
      statsLoading.value = true; statsError.value = ''
      try {
        const html = await api.getDomainStats(domainId.value)
        _revokeStatsUrl()
        statsUrl.value = URL.createObjectURL(new Blob([html], { type: 'text/html' }))
      } catch (e) {
        statsError.value = e.message || 'No se pudo generar el informe'
      } finally { statsLoading.value = false }
    }
    onBeforeUnmount(_revokeStatsUrl)

    const _syncAdv = () => {
      advNginx.value  = domain.value?.custom_nginx_config  || ''
      advApache.value = domain.value?.custom_apache_config || ''
      authEnabled.value = !!domain.value?.httpauth_enabled
      authUser.value = domain.value?.httpauth_user || ''
      authPass.value = ''
      authFolders.value = (domain.value?.httpauth_folders || []).map(f => ({ ...f, password: '', saved: true }))
      authMode.value = authEnabled.value ? 'site' : (authFolders.value.length ? 'folders' : 'off')
      // Tarjetas que antes vivían en "Editar dominio"
      ipv4Sel.value = domain.value?.ipv4 || null
      redirForm.value = {
        enabled: !!domain.value?.redirect_to,
        url:     domain.value?.redirect_to || '',
        docroot: domain.value?.custom_docroot || '',
      }
      redirError.value = ''
      rlForm.value = {
        enabled: !!domain.value?.rate_limit_enabled,
        rps:     domain.value?.rate_limit_rps   || 10,
        burst:   domain.value?.rate_limit_burst ?? 20,
      }
    }

    // ── Red: IPv4 dedicada o compartida ──
    const serverIps = ref([])
    const ipv4Sel = ref(null)
    const ipv4Saving = ref(false)
    let _ipsLoaded = false
    const loadServerIps = async () => {
      if (_ipsLoaded) return
      try {
        const data = (await api.getServerIps()) || []
        serverIps.value = data.filter(ip => !ip.is_ipv6 && ip.is_active && ip.address !== domain.value?.server_ipv4)
        _ipsLoaded = true
      } catch { serverIps.value = [] }
    }
    const saveIpv4 = async () => {
      const target = ipv4Sel.value || null
      const label = target || `la IP principal del servidor${domain.value.server_ipv4 ? ' (' + domain.value.server_ipv4 + ')' : ''}`
      if (!confirm(`¿Pasar ${domain.value.domain_name} a ${label}?\n\nSe regenera la web, el correo del dominio sale por esa IP y sus registros A de DNS que apuntaban a la IP anterior se actualizan.`)) return
      ipv4Saving.value = true
      try {
        await api.updateDomain(domainId.value, { ipv4: target })
        store.showNotification('IPv4 del dominio actualizada', 'success')
        await reloadDomain()
      } catch (e) { store.showNotification('Error: ' + e.message, 'danger') }
      finally { ipv4Saving.value = false }
    }

    // ── Redirección y raíz de documentos ──
    const redirForm = ref({ enabled: false, url: '', docroot: '' })
    const redirSaving = ref(false)
    const redirError = ref('')
    const redirChanged = computed(() => {
      const d = domain.value || {}
      const url = redirForm.value.enabled ? redirForm.value.url.trim() : ''
      const dr  = redirForm.value.enabled ? '' : redirForm.value.docroot.trim()
      return url !== (d.redirect_to || '') || dr !== (d.custom_docroot || '')
    })
    const saveRedirect = async () => {
      redirError.value = ''
      const url = redirForm.value.url.trim()
      const dr  = redirForm.value.docroot.trim()
      if (redirForm.value.enabled) {
        if (!url) { redirError.value = 'Introduce la URL de destino.'; return }
        if (!/^https?:\/\//i.test(url)) { redirError.value = 'La URL debe empezar por http:// o https://'; return }
      } else if (dr) {
        if (!dr.startsWith('/')) { redirError.value = 'Debe ser una ruta absoluta (empieza por /).'; return }
        if (dr.includes('..')) { redirError.value = 'La ruta no puede contener "..".'; return }
      }
      if (redirForm.value.enabled &&
          !confirm(`¿Redirigir ${domain.value.domain_name} a ${url}?\n\nLa web de este dominio dejará de servirse mientras la redirección esté activa.`)) return
      redirSaving.value = true
      try {
        await api.updateDomain(domainId.value, {
          redirect_to:    redirForm.value.enabled ? url : '',
          custom_docroot: redirForm.value.enabled ? '' : dr,
        })
        store.showNotification('Redirección y raíz de documentos aplicadas', 'success')
        await reloadDomain()
      } catch (e) { redirError.value = e.message || 'No se pudo aplicar' }
      finally { redirSaving.value = false }
    }

    // ── Límite de peticiones por IP ──
    const rlPresets = [
      { key: 'normal', label: 'Web normal (recomendado)', rps: 10, burst: 20, desc: 'Webs corporativas, blogs, WordPress.' },
      { key: 'high',   label: 'Tienda o web con mucho tráfico', rps: 20, burst: 50, desc: 'WooCommerce, mucho AJAX o oficinas con IP compartida.' },
      { key: 'strict', label: 'Bajo ataque', rps: 3, burst: 10, desc: 'Temporal: corta en seco a quien abuse.' },
    ]
    const rlForm = ref({ enabled: false, rps: 10, burst: 20 })
    const rlSaving = ref(false)
    const rlChanged = computed(() => {
      const d = domain.value || {}
      if (rlForm.value.enabled !== !!d.rate_limit_enabled) return true
      return rlForm.value.enabled &&
        (rlForm.value.rps !== (d.rate_limit_rps || 10) || rlForm.value.burst !== (d.rate_limit_burst ?? 20))
    })
    const saveRateLimit = async () => {
      rlSaving.value = true
      try {
        await api.setDomainRateLimit(domainId.value, rlForm.value.enabled, rlForm.value.rps, rlForm.value.burst)
        store.showNotification(rlForm.value.enabled ? 'Límite de peticiones activado' : 'Límite de peticiones desactivado', 'success')
        await reloadDomain()
      } catch (e) { store.showNotification('Error: ' + e.message, 'danger') }
      finally { rlSaving.value = false }
    }

    // ── PHP: funciones de sistema ──
    const hardeningSaving = ref(false)
    const toggleHardening = async () => {
      const relax = !domain.value.php_hardening_relaxed
      if (relax && !confirm('¿Permitir las funciones de sistema (exec, shell_exec…) en este dominio?\n\nHazlo solo si una aplicación legítima lo necesita: es lo que aprovecha el malware si la web se infecta.')) return
      hardeningSaving.value = true
      try {
        await api.setDomainPhpHardening(domainId.value, relax)
        store.showNotification(relax ? 'Funciones de sistema permitidas' : 'Funciones de sistema bloqueadas', 'success')
        await reloadDomain()
      } catch (e) { store.showNotification('Error: ' + e.message, 'danger') }
      finally { hardeningSaving.value = false }
    }
    // ── Dominios alias ──
    const aliases = ref([])
    const aliasData = ref({ ssl_enabled: false, dns: null, main_dns_here: false })
    const aliasLoaded = ref(false)
    const aliasBusy = ref(false)
    const aliasNew = ref('')
    const aliasNewMode = ref('redirect')
    const aliasExample = computed(() => {
      const n = domain.value?.domain_name || 'dominio.com'
      const base = n.replace(/\.[^.]+$/, '')
      return n.endsWith('.es') ? `${base}.com` : `${base}.es`
    })
    const _sslNote = (ssl) => {
      if (!ssl) return ''
      if (ssl.error) return ' El certificado no se pudo actualizar: ' + ssl.error
      if (ssl.skipped?.length) return ' Entrará en el certificado cuando su DNS apunte a este servidor.'
      return ssl.changed ? ' Certificado SSL actualizado.' : ''
    }
    const loadAliases = async () => {
      try {
        const r = await api.getDomainAliases(domainId.value)
        aliases.value = r.aliases || []
        aliasData.value = { ssl_enabled: !!r.ssl_enabled, dns: r.dns || null, main_dns_here: !!r.main_dns_here }
      } catch (e) { store.showNotification('Error cargando alias: ' + e.message, 'danger') }
      finally { aliasLoaded.value = true }
    }
    const addAlias = async () => {
      const name = aliasNew.value.trim()
      if (!name) return
      aliasBusy.value = true
      try {
        const r = await api.addDomainAlias(domainId.value, name, aliasNewMode.value === 'redirect')
        let dnsNote = ''
        if (r.dns_zone?.created) dnsNote = ' Zona DNS creada.'
        else if (r.dns_zone?.error) dnsNote = ' No se pudo crear su zona DNS: ' + r.dns_zone.error
        const warn = r.ssl?.error || r.dns_zone?.error
        store.showNotification(`Alias ${r.alias.alias_name} añadido.` + dnsNote + _sslNote(r.ssl), warn ? 'warning' : 'success')
        aliasNew.value = ''
        await loadAliases()
      } catch (e) { store.showNotification('Error: ' + e.message, 'danger') }
      finally { aliasBusy.value = false }
    }
    const setAliasMode = async (a, redirect) => {
      aliasBusy.value = true
      try {
        await api.updateDomainAlias(domainId.value, a.id, redirect)
        store.showNotification(redirect ? `${a.alias_name} ahora redirige al dominio principal` : `${a.alias_name} ahora muestra la misma web`, 'success')
        await loadAliases()
      } catch (e) { store.showNotification('Error: ' + e.message, 'danger'); await loadAliases() }
      finally { aliasBusy.value = false }
    }
    const removeAlias = async (a) => {
      if (!confirm(`¿Quitar el alias ${a.alias_name}?\n\nDejará de llevar a esta web y se quitará del certificado SSL.`)) return
      aliasBusy.value = true
      try {
        const r = await api.deleteDomainAlias(domainId.value, a.id)
        store.showNotification(`Alias ${a.alias_name} quitado.` + (r.dns_zone_removed ? ' Su zona DNS también.' : '') + _sslNote(r.ssl), 'success')
        await loadAliases()
      } catch (e) { store.showNotification('Error: ' + e.message, 'danger') }
      finally { aliasBusy.value = false }
    }
    const createAliasDns = async (a) => {
      aliasBusy.value = true
      try {
        await api.createDomainAliasDns(domainId.value, a.id)
        store.showNotification(`Zona DNS de ${a.alias_name} creada. Su registrador debe usar los nameservers de este panel.`, 'success')
        await loadAliases()
      } catch (e) { store.showNotification('Error: ' + e.message, 'danger') }
      finally { aliasBusy.value = false }
    }
    const retryAliasSsl = async () => {
      aliasBusy.value = true
      try {
        const r = await api.retryDomainAliasSsl(domainId.value)
        store.showNotification('Certificado revisado.' + _sslNote(r.ssl), r.ssl?.error ? 'warning' : 'success')
        await loadAliases()
      } catch (e) { store.showNotification('Error: ' + e.message, 'danger') }
      finally { aliasBusy.value = false }
    }

    watch(tab, (t) => { if (t === 'ipv6') loadServerIps(); if (t === 'aliases') loadAliases() })

    // ── Escaneo de malware (pestaña Protección) ──
    const mw = ref(null)
    const mwScanning = ref(false)
    const mwBusy = ref(null)
    let mwTimer = null
    const mwOpen = computed(() => (mw.value?.findings || []).filter(f => f.status === 'open').length)
    const mwOpenHigh = computed(() => (mw.value?.findings || []).filter(f => f.status === 'open' && f.severity === 'alta').length)
    const loadMalware = async () => {
      try { mw.value = await api.getDomainMalware(domainId.value) } catch { /* sin permisos o sin web */ }
      clearTimeout(mwTimer)
      if (tab.value === 'bots' && (mw.value?.running || mw.value?.global_running))
        mwTimer = setTimeout(loadMalware, mw.value?.running ? 8000 : 20000)   // el general: más espaciado
    }
    const mwScan = async () => {
      mwScanning.value = true
      try {
        const r = await api.scanDomainMalware(domainId.value)
        store.showNotification(r.message, 'success')
        setTimeout(loadMalware, 1500)
      } catch (e) { store.showNotification(e.message, 'danger') }
      finally { mwScanning.value = false }
    }
    const mwAct = async (f, action) => {
      if (action === 'quarantine' && !window.confirm(`¿Sacar ${f.path} de la web? Se guarda en la cuarentena y se puede restaurar.`)) return
      mwBusy.value = f.id
      try {
        const r = await api.domainMalwareAction(domainId.value, f.id, action)
        store.showNotification(r.message, 'success')
        await loadMalware()
      } catch (e) { store.showNotification(e.message, 'danger') }
      finally { mwBusy.value = null }
    }
    watch(tab, (t) => { if (t === 'bots') loadMalware() })
    onBeforeUnmount(() => clearTimeout(mwTimer))

    // ── Hotlinking (pestaña Protección) ──
    const hlTypes = [
      { key: 'images', label: 'Imágenes', desc: 'jpg, png, gif, webp, svg…' },
      { key: 'media',  label: 'Vídeo y audio', desc: 'mp4, webm, mp3…' },
      { key: 'docs',   label: 'Documentos', desc: 'pdf, zip, docx, xlsx…' },
    ]
    const hlForm = ref({ enabled: false, types: ['images'], allow_search: true })
    const hlAllowText = ref('')
    const hlSaving = ref(false)
    const hlError = ref('')
    const _hlFill = (h) => {
      h = h || {}
      hlForm.value = { enabled: !!h.enabled, types: [...(h.types?.length ? h.types : ['images'])],
                       allow_search: h.allow_search !== false }
      hlAllowText.value = (h.allow || []).join('\n')
    }
    const _hlPayload = () => ({ ...hlForm.value, allow: hlAllowText.value.split(/[\s,;]+/).filter(Boolean) })
    const hlChanged = computed(() => {
      const h = domain.value?.hotlink_settings || {}
      const saved = { enabled: !!h.enabled, types: h.types?.length ? h.types : ['images'],
                      allow_search: h.allow_search !== false, allow: h.allow || [] }
      const now = _hlPayload()
      return JSON.stringify(saved) !== JSON.stringify({ ...now, types: hlTypes.map(t => t.key).filter(k => now.types.includes(k)) })
    })
    watch(() => domain.value?.hotlink_settings, (h) => _hlFill(h), { immediate: true })
    const saveHotlink = async () => {
      hlSaving.value = true; hlError.value = ''
      try {
        const r = await api.saveDomainHotlink(domainId.value, _hlPayload())
        store.showNotification(r.message || 'Protección contra hotlinking guardada', 'success')
        await reloadDomain()
      } catch (e) {
        hlError.value = e.message || 'No se pudo aplicar la protección'
      } finally { hlSaving.value = false }
    }

    // ── Acceso por país/IP (pestaña Protección) ──
    const acc = ref(null)
    const accForm = ref({ site_mode: 'off', site_countries: [], login_countries: [], cloudflare_only: false })
    const accAllowText = ref('')
    const accBlockText = ref('')
    const accSaving = ref(false)
    const accError = ref('')
    const accModes = [
      { key: 'off',   label: 'Sin filtro por país', desc: 'Entra todo el mundo' },
      { key: 'allow', label: 'Solo desde estos países', desc: 'Lo habitual en una web local' },
      { key: 'block', label: 'Todos menos estos países', desc: 'Cortar el origen de ataques' },
    ]
    const _lines = (t) => t.split(/[\s,;]+/).map(x => x.trim()).filter(Boolean)
    const _accPayload = () => ({
      site_mode: accForm.value.site_mode,
      site_countries: accForm.value.site_mode === 'off' ? [] : accForm.value.site_countries,
      login_countries: accForm.value.login_countries,
      ip_allow: _lines(accAllowText.value),
      ip_block: _lines(accBlockText.value),
      cloudflare_only: !!accForm.value.cloudflare_only,
    })
    const _accFill = (rules) => {
      accForm.value = { site_mode: rules.site_mode || 'off', site_countries: [...(rules.site_countries || [])],
                        login_countries: [...(rules.login_countries || [])],
                        cloudflare_only: !!rules.cloudflare_only }
      accAllowText.value = (rules.ip_allow || []).join('\n')
      accBlockText.value = (rules.ip_block || []).join('\n')
    }
    const accActive = computed(() => {
      const r = acc.value?.rules
      return !!r && !!((r.site_mode !== 'off' && r.site_countries.length) || r.login_countries.length
                       || r.ip_block.length || r.cloudflare_only)
    })
    const accChanged = computed(() => {
      if (!acc.value) return false
      const r = acc.value.rules
      const saved = { site_mode: r.site_mode, site_countries: r.site_mode === 'off' ? [] : r.site_countries,
                      login_countries: r.login_countries, ip_allow: r.ip_allow, ip_block: r.ip_block,
                      cloudflare_only: !!r.cloudflare_only }
      return JSON.stringify(saved) !== JSON.stringify(_accPayload())
    })
    const accHasMyIp = computed(() => _lines(accAllowText.value).includes(acc.value?.me?.ip))
    const addMyIp = () => {
      const t = accAllowText.value.trim()
      accAllowText.value = (t ? t + '\n' : '') + acc.value.me.ip
    }
    const countryName = (cc) => acc.value?.countries.find(c => c.cc === cc)?.name || cc
    let accRetry = null
    const loadAccess = async () => {
      try {
        acc.value = await api.getDomainAccess(domainId.value)
        _accFill(acc.value.rules)
        // La lista de países se prepara en segundo plano la primera vez (~30 s)
        clearTimeout(accRetry)
        if (!acc.value.countries_ready) accRetry = setTimeout(loadAccess, 10000)
      } catch (e) { accError.value = e.message || 'No se pudieron cargar las reglas' }
    }
    const saveAccess = async (confirm = false) => {
      accSaving.value = true; accError.value = ''
      try {
        const r = await api.saveDomainAccess(domainId.value, { ..._accPayload(), confirm_self_block: confirm })
        acc.value = { ...acc.value, rules: r.rules }
        _accFill(r.rules)
        store.showNotification('Reglas de acceso aplicadas', 'success')
      } catch (e) {
        if (e.status === 409 && !confirm) {
          accSaving.value = false
          if (window.confirm(e.message + '\n\n¿Aplicar de todos modos?')) return saveAccess(true)
          return
        }
        accError.value = e.message || 'No se pudieron aplicar las reglas'
      } finally { accSaving.value = false }
    }
    watch(tab, (t) => { if (t === 'bots' && !acc.value) loadAccess() })
    onBeforeUnmount(() => clearTimeout(accRetry))

    // ── Consumo de CPU/RAM (pool PHP-FPM) ──
    const res = ref(null)
    const resRange = ref('24h')
    const resLoading = ref(false)
    const resError = ref('')
    let resTimer = null
    const loadResources = async () => {
      resLoading.value = true; resError.value = ''
      try { res.value = await api.getDomainResources(domainId.value, resRange.value) }
      catch (e) { resError.value = e.message || 'No se pudo cargar el consumo' }
      finally { resLoading.value = false }
    }
    const setResRange = (r) => { resRange.value = r; loadResources() }
    // Resumen de 24 h para la tarjeta Recursos del Resumen
    const resDay = ref(null)
    const loadResDay = async () => {
      try { resDay.value = (await api.getDomainResources(domainId.value, '24h')).summary } catch {}
    }
    const resCpu = computed(() => (res.value?.points || []).map(p => ({ ts: p.ts, value: p.cpu })))
    const resMem = computed(() => (res.value?.points || []).map(p => ({ ts: p.ts, value: p.mem })))
    const resHasData = computed(() => (res.value?.points || []).some(p => p.cpu || p.mem || p.procs))
    const fmtResMB = (mb) => (mb >= 1024 ? (mb / 1024).toFixed(1) + ' GB' : Math.round(mb || 0) + ' MB')
    const fmtCpuTime = (s) => {
      if (s >= 3600) return (s / 3600).toFixed(1) + ' h'
      if (s >= 60) return Math.round(s / 60) + ' min'
      return Math.round(s) + ' s'
    }
    // Mientras la pestaña está abierta, refresca cada minuto (el "Ahora" cambia cada 10 s)
    watch(tab, (t) => {
      clearInterval(resTimer); resTimer = null
      if (t === 'resources') {
        loadResources()
        resTimer = setInterval(() => { if (!document.hidden) loadResources() }, 60000)
      }
    })
    onBeforeUnmount(() => clearInterval(resTimer))
    const saveCustomConfig = async () => {
      advSaving.value = true; advError.value = ''
      try {
        await api.updateDomainCustomConfig(domainId.value, {
          custom_nginx_config:  advNginx.value,
          custom_apache_config: advApache.value,
        })
        store.showNotification('Directivas aplicadas', 'success')
        await reloadDomain()
      } catch (e) {
        advError.value = e.message || 'No se pudo aplicar la configuración'
      } finally { advSaving.value = false }
    }
    // ── Plantilla web (tab Avanzado) ──
    const templates = ref([])
    const tplSelected = ref(null)
    const tplApplying = ref(false)
    const tplError = ref('')
    const templateCategories = TEMPLATE_CATEGORIES
    const tplPreview = computed(() => templates.value.find(t => t.id === tplSelected.value) || null)
    const tplPhp = computed(() => parseTemplatePhp(tplPreview.value))
    let _templatesLoaded = false
    const loadTemplates = async () => {
      if (_templatesLoaded) return
      try { templates.value = (await api.getTemplates()) || []; _templatesLoaded = true }
      catch (e) { templates.value = [] }
    }
    const applyTemplate = async () => {
      const tpl = tplPreview.value
      if (!tpl) return
      if (!confirm(`¿Aplicar la plantilla "${tpl.name}" a ${domain.value.domain_name}?\n\n` +
                   'Se regenera la configuración web del dominio. Si la validación falla, se restaura la anterior.')) return
      tplApplying.value = true; tplError.value = ''
      try {
        await api.applyTemplate(domainId.value, tpl.id, {})
        store.showNotification(`Plantilla "${tpl.name}" aplicada`, 'success')
        tplSelected.value = null
        await reloadDomain()
      } catch (e) {
        tplError.value = e.message || 'No se pudo aplicar la plantilla'
      } finally { tplApplying.value = false }
    }
    watch(tab, (t) => { if (t === 'advanced') loadTemplates() })

    const saveHttpauth = async () => {
      authSaving.value = true; authError.value = ''
      try {
        await api.updateDomainHttpauth(domainId.value, {
          mode: authMode.value,
          user: authUser.value,
          password: authPass.value || null,
          folders: authMode.value === 'folders'
            ? authFolders.value.filter(f => f.path.trim()).map(f => ({ path: f.path, user: f.user, password: f.password || null }))
            : [],
        })
        store.showNotification(authMode.value === 'off' ? 'Protección desactivada' : 'Protección aplicada', 'success')
        authPass.value = ''
        await reloadDomain()
      } catch (e) {
        authError.value = e.message || 'No se pudo aplicar la protección'
      } finally { authSaving.value = false }
    }

    // ── Aviso de ataque WordPress (banner superior) ──────────────────────────
    const wpAttack = ref(null)      // {under_attack, xmlrpc_hits, wplogin_hits, threshold}
    const wpAttackBusy = ref(false)
    const loadWpAttack = async () => {
      // Solo tiene sentido si el dominio tiene WordPress; el endpoint igualmente
      // devuelve under_attack=false si no hay tráfico de ataque.
      try {
        // api.get() devuelve el JSON directamente (no envuelto en {data}).
        const r = await api.getDomainWpProtection(domainId.value)
        const a = r.attack || null
        // No avisar de lo que ya está mitigado en este dominio.
        if (a && a.under_attack) {
          const stillXmlrpc = a.xmlrpc_hits >= a.threshold && !r.xmlrpc_blocked
          const stillLogin  = a.wplogin_hits >= a.threshold && (r.wp_login_ratelimit || 0) === 0
          a.under_attack = stillXmlrpc || stillLogin
          if (!stillXmlrpc) a.xmlrpc_hits = 0
          if (!stillLogin) a.wplogin_hits = 0
        }
        wpAttack.value = a
      } catch (e) { wpAttack.value = null }
    }
    const protectFromBanner = async () => {
      wpAttackBusy.value = true
      try {
        await api.setDomainWpProtection(domainId.value, { xmlrpc_blocked: true, wp_login_ratelimit: 3 })
        store.showNotification('Protección activada: el ataque queda mitigado', 'success')
        wpAttack.value = null
      } catch (e) {
        store.showNotification('Error: ' + (e.message || 'no se pudo activar'), 'danger')
      } finally { wpAttackBusy.value = false }
    }

    const loadDomain = async () => {
      loading.value = true
      try {
        domain.value = await api.getDomain(domainId.value)
        _syncAdv()
        loadWpAttack()  // en segundo plano, no bloquea la vista
      } catch (e) {
        store.showNotification('Error al cargar el dominio', 'danger')
        domain.value = null
      } finally { loading.value = false }
    }
    const reloadDomain = async () => {
      domain.value = await api.getDomain(domainId.value)
      _syncAdv()
      loadSslState()
    }

    // ── SSL real (puede diferir de domain.ssl_enabled si se activó fuera del panel) ──
    const sslActive = ref(null)  // null = no cargado, true/false = estado real
    const loadSslState = async () => {
      try {
        const data = await api.getDomainSSL(domainId.value)
        sslActive.value = !!(data.ssl_enabled || data.cert_info)
      } catch { sslActive.value = false }
    }

    // ── Disco ──
    const disk = ref(null)
    const diskLoading = ref(false)
    const loadDisk = async () => {
      diskLoading.value = true
      try { disk.value = await api.getDomainDisk(domainId.value) }
      catch { store.showNotification('Error midiendo disco', 'danger') }
      finally { diskLoading.value = false }
    }

    // ── Cache ──
    const cacheSaving = ref(false)
    const toggleCache = async () => {
      cacheSaving.value = true
      try {
        const enabled = !domain.value.fastcgi_cache_enabled
        await api.setDomainCache(domainId.value, enabled, domain.value.fastcgi_cache_ttl_minutes || 60)
        store.showNotification(enabled ? 'Cache activada' : 'Cache desactivada', 'success')
        await reloadDomain()
      } catch (e) { store.showNotification('Error: ' + e.message, 'danger') }
      finally { cacheSaving.value = false }
    }
    const purgeCache = async () => {
      if (!confirm(`¿Purgar la cache de ${domain.value.domain_name}?`)) return
      cacheSaving.value = true
      try { const r = await api.purgeDomainCache(domainId.value); store.showNotification(`Cache purgada — ${r.freed_mb} MB`, 'success') }
      catch (e) { store.showNotification('Error: ' + e.message, 'danger') }
      finally { cacheSaving.value = false }
    }

    // ── PHP ──
    const phpLoading = ref(false), phpSaving = ref(false)
    const phpDirectives = ref({}), phpDefaults = ref({}), phpForm = ref({}), phpHasPool = ref(false)
    const loadPhp = async () => {
      phpLoading.value = true
      try {
        const cfg = await api.getDomainPhpConfig(domainId.value)
        phpDirectives.value = cfg.directives || {}
        phpDefaults.value = cfg.server_defaults || {}
        phpHasPool.value = cfg.has_pool
        const form = {}
        for (const key of Object.keys(phpDirectives.value)) {
          form[key] = (cfg.overrides && cfg.overrides[key] != null) ? cfg.overrides[key] : ''
        }
        phpForm.value = form
      } catch (e) { store.showNotification('Error config PHP: ' + e.message, 'danger') }
      finally { phpLoading.value = false }
      // Cargar también el tuning FPM y el Redis dedicado (mismo tab)
      loadFpm()
      loadRedis()
    }
    const savePhp = async () => {
      phpSaving.value = true
      try {
        const overrides = {}
        for (const [k, v] of Object.entries(phpForm.value)) if (String(v).trim() !== '') overrides[k] = String(v).trim()
        await api.setDomainPhpConfig(domainId.value, overrides)
        store.showNotification('Configuración PHP aplicada', 'success')
      } catch (e) { store.showNotification('Error: ' + e.message, 'danger') }
      finally { phpSaving.value = false }
    }
    const changePHP = async (version) => {
      try {
        await api.changePHPVersion(domainId.value, version)
        store.showNotification(`PHP cambiado a ${version}`, 'success')
        await reloadDomain(); await loadPhp()
      } catch (e) { store.showNotification('Error: ' + e.message, 'danger'); await reloadDomain() }
    }

    // ── PHP-FPM: tuning de recursos del pool ──
    const fpmLoaded = ref(false), fpmSaving = ref(false), fpmAdvanced = ref(false)
    const fpmPresets = ref({}), fpmCaps = ref({ 'pm.max_children': 50, 'pm.max_requests': 5000 })
    const fpmPreset = ref('medium')
    const fpmManual = ref({})   // pm.* efectivos (preset resuelto + ajustes del usuario)

    const loadFpm = async () => {
      try {
        const cfg = await api.getDomainFpmConfig(domainId.value)
        fpmPresets.value = cfg.presets || {}
        fpmCaps.value = cfg.caps || fpmCaps.value
        fpmPreset.value = (cfg.tuning && cfg.tuning.preset) || cfg.default_preset || 'medium'
        // El manual arranca con las directivas efectivas (preset resuelto).
        // Así el "ajuste avanzado" siempre muestra valores reales coherentes.
        fpmManual.value = { ...(cfg.effective || {}) }
        // Si el dominio tenía manual guardado, marcarlo encima
        if (cfg.tuning && cfg.tuning.manual) {
          fpmManual.value = { ...fpmManual.value, ...cfg.tuning.manual }
          fpmAdvanced.value = true
        }
        fpmLoaded.value = true
      } catch (e) { store.showNotification('Error config FPM: ' + e.message, 'danger') }
    }

    // Al elegir un preset, resolvemos sus directivas y reseteamos el manual a ellas.
    const selectFpmPreset = (key) => {
      fpmPreset.value = key
      const p = fpmPresets.value[key] || {}
      const eff = {}
      for (const [k, v] of Object.entries(p)) {
        if (k !== 'label' && k !== 'description') eff[k] = v
      }
      fpmManual.value = eff
    }

    // ¿El manual difiere del preset puro? Si sí, enviamos manual; si no, solo preset.
    const fpmManualDiffersFromPreset = () => {
      const p = fpmPresets.value[fpmPreset.value] || {}
      for (const [k, v] of Object.entries(fpmManual.value)) {
        if (k === 'label' || k === 'description') continue
        if (String(p[k]) !== String(v)) return true
      }
      return false
    }

    const fpmEffectiveChildren = computed(() => Number(fpmManual.value['pm.max_children']) || 10)
    const fpmEstimatedRamMb = computed(() => fpmEffectiveChildren.value * 40)

    const saveFpm = async () => {
      fpmSaving.value = true
      try {
        const tuning = { preset: fpmPreset.value }
        if (fpmAdvanced.value && fpmManualDiffersFromPreset()) {
          // Solo enviamos las claves tuneables relevantes
          const keys = ['pm','pm.max_children','pm.max_requests','pm.process_idle_timeout',
                        'pm.start_servers','pm.min_spare_servers','pm.max_spare_servers']
          const manual = {}
          for (const k of keys) if (fpmManual.value[k] != null && fpmManual.value[k] !== '') manual[k] = fpmManual.value[k]
          tuning.manual = manual
        }
        const res = await api.setDomainFpmConfig(domainId.value, tuning)
        fpmManual.value = { ...(res.effective || fpmManual.value) }
        store.showNotification('Recursos PHP-FPM aplicados', 'success')
      } catch (e) { store.showNotification('Error: ' + e.message, 'danger') }
      finally { fpmSaving.value = false }
    }

    // ── Redis dedicado (caché de objetos) ──
    const redisLoaded = ref(false), redisSaving = ref(false)
    const redisEnabled = ref(false), redisMaxMemory = ref(64)
    const redisStatus = ref({ available: false, enabled: false, active: false })
    // Abre la guía de Redis que toca: Laravel si lo es (plantilla o app detectada)
    const isLaravelDomain = computed(() =>
      /laravel/i.test(domain.value?.applied_template_name || '') ||
      /laravel/i.test(detectedApp.value?.app || ''))

    const redisMemoryOptions = computed(() => {
      const cap = redisStatus.value.maxmemory_cap_mb || 256
      return [32, 64, 128, 256, 512].filter(mb => mb <= cap)
    })

    const loadRedis = async () => {
      try {
        const st = await api.getDomainRedis(domainId.value)
        redisStatus.value = st
        redisEnabled.value = !!st.enabled
        redisMaxMemory.value = st.maxmemory_mb || st.db_maxmemory_mb || st.default_maxmemory_mb || 64
        redisLoaded.value = true
      } catch (e) { store.showNotification('Error config Redis: ' + e.message, 'danger') }
    }

    const saveRedis = async () => {
      redisSaving.value = true
      try {
        const st = await api.setDomainRedis(domainId.value, redisEnabled.value, redisMaxMemory.value)
        redisStatus.value = st
        store.showNotification(redisEnabled.value
          ? 'Redis del dominio activado' : 'Redis del dominio desactivado', 'success')
      } catch (e) { store.showNotification('Error: ' + e.message, 'danger') }
      finally { redisSaving.value = false }
    }

    // ── Logs ──
    const logTab = ref('access'), logLines = ref(200), logsLoading = ref(false)
    const logSearch = ref('')
    const logsData = ref({ exists: false, lines: [], path: '' })

    const loadLogs = async () => {
      logsLoading.value = true
      try {
        const data = await api.getDomainLogs(domainId.value, logTab.value, logLines.value)
        // Invertir: líneas más nuevas arriba
        if (data.lines) data.lines = [...data.lines].reverse()
        logsData.value = data
      }
      catch (e) { logsData.value = { exists: false, lines: [], path: '', message: e.message } }
      finally { logsLoading.value = false }
    }
    const switchLog = (t) => { logTab.value = t; logSearch.value = ''; loadLogs() }

    const filteredLogLines = computed(() => {
      if (!logSearch.value.trim()) return logsData.value.lines || []
      const q = logSearch.value.toLowerCase()
      return (logsData.value.lines || []).filter(l => l.toLowerCase().includes(q))
    })

    const logLineClass = (line) => {
      if (/\s(5\d{2})\s/.test(line) || /\[error\]|\[crit\]|\[emerg\]/i.test(line)) return 'log-error'
      if (/\s(4\d{2})\s/.test(line) || /\[warn\]/i.test(line)) return 'log-warn'
      if (/\s(2\d{2})\s/.test(line)) return 'log-ok'
      return ''
    }

    const highlightLog = (line) => {
      if (!logSearch.value.trim()) return escHtml(line)
      const q = logSearch.value
      const re = new RegExp(q.replace(/[.*+?^${}()|[\]\\]/g, '\\$&'), 'gi')
      return escHtml(line).replace(re, m => `<mark class="log-mark">${m}</mark>`)
    }

    const escHtml = (s) => s.replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;')

    // ── Acciones ──
    const downloading = ref(false)
    const downloadLabel = ref('Descargar sitio')
    const downloadSite = async () => {
      if (downloading.value) return
      downloading.value = true
      store.showNotification('Preparando la descarga… con webs grandes tarda unos minutos; puedes seguir usando el panel.', 'info')
      try {
        await api.downloadDomainSite(domainId.value, (j) => {
          const pct = j.total_bytes ? Math.min(99, Math.floor(100 * j.done_bytes / j.total_bytes)) : 0
          downloadLabel.value = j.state === 'running' ? `Preparando… ${pct}%` : 'Descargando…'
        })
      } catch (e) { store.showNotification('Error al descargar: ' + e.message, 'danger') }
      finally { downloading.value = false; downloadLabel.value = 'Descargar sitio' }
    }
    const suspend = async () => {
      if (!confirm(`¿Suspender ${domain.value.domain_name}?`)) return
      try { await api.suspendDomain(domainId.value); store.showNotification('Dominio suspendido', 'warning'); await reloadDomain() }
      catch (e) { store.showNotification('Error: ' + e.message, 'danger') }
    }
    const unsuspend = async () => {
      try { await api.unsuspendDomain(domainId.value); store.showNotification('Dominio reactivado', 'success'); await reloadDomain() }
      catch (e) { store.showNotification('Error: ' + e.message, 'danger') }
    }
    // El borrado tarda (archivos, vhost, pool PHP, DNS, correo…): el botón queda
    // en «Eliminando…» y bloqueado hasta que el servidor responde.
    const removing = ref(false)
    const remove = async () => {
      if (removing.value) return
      if (!confirm('¿Eliminar este dominio? Se borrarán todos sus archivos.')) return
      removing.value = true
      store.showNotification(`Eliminando ${domain.value?.domain_name || 'el dominio'}… puede tardar unos segundos`, 'info')
      try { await api.deleteDomain(domainId.value); store.showNotification('Dominio eliminado', 'success'); router.push('/domains') }
      catch (e) { store.showNotification('Error: ' + e.message, 'danger') }
      finally { removing.value = false }
    }
    const goFiles = () => router.push({ path: '/files', query: { domain: domainId.value } })

    // ── Detección de app instalada (decide instalar vs gestionar) ──
    const detectedApp = ref({ app: null, managed: false })
    const loadDetectedApp = async () => {
      try {
        const r = await api.getDomainApp(domainId.value)
        detectedApp.value = r.data || { app: null, managed: false }
      } catch (e) { detectedApp.value = { app: null, managed: false } }
    }
    const appLabel = (a) => ({ wordpress: 'WordPress', laravel: 'Laravel', nextcloud: 'Nextcloud', prestashop: 'PrestaShop', unknown: 'Aplicación' }[a] || 'Aplicación')

    // ── Autoinstalador de apps ──
    const appForm = ref({ app: 'wordpress', admin_user: 'admin', admin_password: '', admin_email: '', locale: 'es_ES' })
    const installing = ref(false)
    const installResult = ref(null)
    // Idiomas de WordPress (los sirve el backend; es_ES por defecto). Fallback
    // mínimo por si la llamada falla, para no dejar el selector vacío.
    const wpLocales = ref([{ code: 'es_ES', label: 'Español (España)' }, { code: 'en_US', label: 'English (US)' }])
    const loadWpLocales = async () => {
      try {
        const r = await api.getWordpressLocales()
        if (r?.locales?.length) wpLocales.value = r.locales
        if (r?.default) appForm.value.locale = r.default
      } catch (e) { /* fallback ya cargado */ }
    }
    loadWpLocales()
    // wordpress/nextcloud/prestashop tienen cuenta admin; wordpress y prestashop piden email
    const appNeedsAdmin = computed(() => ['wordpress', 'nextcloud', 'prestashop'].includes(appForm.value.app))
    const appNeedsEmail = computed(() => ['wordpress', 'prestashop'].includes(appForm.value.app))
    const doInstallApp = async () => {
      if (appNeedsAdmin.value) {
        if (!appForm.value.admin_password || appForm.value.admin_password.length < 8) {
          store.showNotification('La contraseña admin debe tener al menos 8 caracteres', 'danger'); return
        }
        if (appNeedsEmail.value && !appForm.value.admin_email) {
          store.showNotification('Indica un email de administrador', 'danger'); return
        }
      }
      // Solo enviamos los campos relevantes para cada app
      const payload = { app: appForm.value.app, admin_user: appForm.value.admin_user }
      if (appNeedsAdmin.value) payload.admin_password = appForm.value.admin_password
      if (appNeedsEmail.value) payload.admin_email = appForm.value.admin_email
      if (appForm.value.app === 'wordpress') payload.locale = appForm.value.locale
      installing.value = true
      installResult.value = null
      try {
        const r = await api.installApp(domainId.value, payload)
        installResult.value = r
        store.showNotification(r.message || 'Aplicación instalada', 'success')
        await reloadDomain()
        await loadDetectedApp()   // tras instalar, la tarjeta pasa a modo gestión
      } catch (e) {
        store.showNotification('Error instalando: ' + e.message, 'danger')
      } finally {
        installing.value = false
      }
    }

    // ── Git deploy ──
    const git = ref(null)
    const gitDeployments = ref([])
    const gitLoading = ref(false)
    const gitSaving = ref(false)
    const gitDeploying = ref(false)
    const gitKeyGen = ref(false)
    const gitRolling = ref('')
    const gitForm = ref({ repo_url: '', branch: 'main', provider: 'github', build_commands: '', keep_releases: 5, shared_paths: '' })

    const loadGit = async () => {
      gitLoading.value = true
      try {
        const r = await api.getGitStatus(domainId.value)
        git.value = r.data
        if (git.value.enabled) {
          gitForm.value.branch = git.value.branch || 'main'
          gitForm.value.build_commands = git.value.build_commands || ''
          gitForm.value.shared_paths = git.value.shared_paths || ''
          gitForm.value.keep_releases = git.value.keep_releases || 5
          await loadGitDeployments()
        }
      } catch (e) { store.showNotification('Error cargando Git: ' + e.message, 'danger') }
      finally { gitLoading.value = false }
    }
    const loadGitDeployments = async () => {
      try { const r = await api.getGitDeployments(domainId.value); gitDeployments.value = r.data || [] }
      catch { gitDeployments.value = [] }
    }
    const genKey = async () => {
      gitKeyGen.value = true
      try {
        const r = await api.genGitDeployKey(domainId.value)
        if (git.value) git.value.deploy_key_pub = r.deploy_key_pub
        store.showNotification('Deploy key generada', 'success')
      } catch (e) { store.showNotification('Error: ' + e.message, 'danger') }
      finally { gitKeyGen.value = false }
    }
    const doSetup = async () => {
      if (!gitForm.value.repo_url.trim()) { store.showNotification('Indica la URL del repositorio', 'danger'); return }
      gitSaving.value = true
      try {
        const r = await api.setupGit(domainId.value, gitForm.value)
        git.value = r.data
        store.showNotification(r.message || 'Repositorio desplegado', 'success')
        await loadGitDeployments()
      } catch (e) { store.showNotification('Error: ' + e.message, 'danger') }
      finally { gitSaving.value = false }
    }
    const doDeploy = async () => {
      gitDeploying.value = true
      try {
        const r = await api.deployGit(domainId.value)
        git.value = r.data
        store.showNotification(r.message || 'Despliegue completado', 'success')
        await loadGitDeployments()
      } catch (e) { store.showNotification('Error: ' + e.message, 'danger'); await loadGitDeployments() }
      finally { gitDeploying.value = false }
    }
    const doRollback = async (releaseName) => {
      if (!confirm(`¿Volver a la release ${releaseName}?`)) return
      gitRolling.value = releaseName
      try {
        const r = await api.rollbackGit(domainId.value, releaseName)
        git.value = r.data
        store.showNotification(r.message || 'Rollback completado', 'success')
        await loadGitDeployments()
      } catch (e) { store.showNotification('Error: ' + e.message, 'danger') }
      finally { gitRolling.value = '' }
    }
    // La URL del webhook es la del panel (lo que hay en la barra del navegador).
    const gitWebhookUrl = computed(() => {
      const p = git.value?.webhook_url || ''
      return p.startsWith('/') ? window.location.origin + p : p
    })
    const saveGitSettings = async () => {
      gitSaving.value = true
      try {
        const r = await api.updateGit(domainId.value, {
          build_commands: gitForm.value.build_commands, shared_paths: gitForm.value.shared_paths,
          keep_releases: gitForm.value.keep_releases })
        git.value = { ...git.value, ...r.data }
        gitForm.value.shared_paths = git.value.shared_paths || ''
        store.showNotification('Ajustes guardados: se aplican en el siguiente despliegue', 'success')
      } catch (e) { store.showNotification('Error: ' + e.message, 'danger') }
      finally { gitSaving.value = false }
    }
    const doDisableGit = async () => {
      if (!confirm('¿Desactivar el despliegue Git? Los archivos actuales se conservan.')) return
      try {
        await api.disableGit(domainId.value)
        store.showNotification('Despliegue Git desactivado', 'success')
        await loadGit()
      } catch (e) { store.showNotification('Error: ' + e.message, 'danger') }
    }
    const copyText = async (txt) => {
      try { await navigator.clipboard.writeText(txt); store.showNotification('Copiado', 'success') }
      catch { store.showNotification('No se pudo copiar', 'warning') }
    }

    // Cargar Git la primera vez que se entra en su pestaña
    watch(tab, (t) => {
      if (t === 'git' && git.value === null) loadGit()
      if (t === 'bots') loadDomainBots()
    })

    // ── Bots por dominio ───────────────────────────────────────────────────
    const KNOWN_BOTS_CATALOG = [
      { id: 'terrabot',       label: 'Terrabot',          pattern: 'terrabot',        description: 'Bot de ataque conocido' },
      { id: 'masscan',        label: 'Masscan',           pattern: 'masscan',         description: 'Scanner de puertos masivo' },
      { id: 'zgrab',          label: 'ZGrab',             pattern: 'zgrab',           description: 'Scanner de vulnerabilidades' },
      { id: 'nikto',          label: 'Nikto',             pattern: 'nikto',           description: 'Scanner de vulnerabilidades web' },
      { id: 'sqlmap',         label: 'SQLMap',            pattern: 'sqlmap',          description: 'Herramienta SQL injection' },
      { id: 'nuclei',         label: 'Nuclei',            pattern: 'nuclei',          description: 'Scanner de vulnerabilidades' },
      { id: 'python_requests',label: 'Python-requests',   pattern: 'python-requests', description: 'Scripts de scraping en Python' },
      { id: 'semrush',        label: 'SemrushBot',        pattern: 'SemrushBot',      description: 'Bot de SEO agresivo' },
      { id: 'ahrefsbot',      label: 'AhrefsBot',         pattern: 'AhrefsBot',       description: 'Bot de SEO agresivo' },
      { id: 'mj12bot',        label: 'MJ12bot',           pattern: 'MJ12bot',         description: 'Bot de SEO agresivo' },
      { id: 'gptbot',         label: 'GPTBot',            pattern: 'GPTBot',          description: 'Bot scraping OpenAI' },
      { id: 'ccbot',          label: 'CCBot',             pattern: 'CCBot',           description: 'Bot Common Crawl (datos IA)' },
      { id: 'bytespider',     label: 'ByteSpider',        pattern: 'Bytespider',      description: 'Bot TikTok/ByteDance' },
    ]

    const domainKnownBots   = ref([])
    const domainCustomBots  = ref([])
    const globalBlockedBots = ref(new Set())  // patrones bloqueados globalmente
    const botsLoading       = ref(false)
    const botsSaving        = ref(false)

    const loadDomainBots = async () => {
      botsLoading.value = true
      try {
        // Cargar lista global para saber cuáles ya están bloqueados
        const globalData = await api.get('/api/security/bad-bots')
        const globalEnabled = (globalData.known_bots || [])
          .filter(b => b.enabled).map(b => b.pattern.toLowerCase())
        const globalCustom = (globalData.custom_patterns || []).map(p => p.toLowerCase())
        globalBlockedBots.value = new Set([...globalEnabled, ...globalCustom])
      } catch { globalBlockedBots.value = new Set() }
      finally { botsLoading.value = false }

      const raw = domain.value?.blocked_user_agents
      let active = []
      try { active = JSON.parse(raw || '[]') } catch { active = [] }
      const activeSet = new Set(active.map(p => p.toLowerCase()))
      domainKnownBots.value = KNOWN_BOTS_CATALOG.map(b => ({
        ...b,
        enabled:       activeSet.has(b.pattern.toLowerCase()),
        globalBlocked: globalBlockedBots.value.has(b.pattern.toLowerCase()),
      }))
      const knownPatterns = new Set(KNOWN_BOTS_CATALOG.map(b => b.pattern.toLowerCase()))
      domainCustomBots.value = active.filter(p => !knownPatterns.has(p.toLowerCase()))
    }

    const toggleBotEnabled = (bot) => {
      if (!bot.globalBlocked) {
        bot.enabled = !bot.enabled
      }
    }

    const saveDomainBots = async () => {
      botsSaving.value = true
      try {
        const patterns = [
          ...domainKnownBots.value.filter(b => b.enabled).map(b => b.pattern),
          ...domainCustomBots.value.filter(p => p.trim()),
        ]
        await api.setDomainBadBots(domainId.value, patterns)
        store.showNotification('Bots actualizados y nginx recargado', 'success')
        await reloadDomain()
        await loadDomainBots()
      } catch (e) {
        store.showNotification('Error: ' + e.message, 'danger')
      } finally {
        botsSaving.value = false
      }
    }

    // ── Modo solo-lectura HTTP ──────────────────────────────────────────────
    const showReadonlyForm = ref(false)
    const readonlyIps = ref('')
    const readonlySaving = ref(false)

    const editReadonlyIps = () => {
      // Rellenar el textarea con las IPs actuales (una por línea)
      try {
        const ips = JSON.parse(domain.value?.allowed_mutation_ips || '[]')
        readonlyIps.value = Array.isArray(ips) ? ips.join('\n') : ''
      } catch { readonlyIps.value = '' }
      showReadonlyForm.value = true
    }

    const saveReadonlyMode = async (enable) => {
      readonlySaving.value = true
      try {
        // Convertir las líneas en un JSON array de IPs válidas
        let ipsJson = null
        if (enable) {
          const ips = readonlyIps.value
            .split('\n').map(s => s.trim()).filter(Boolean)
          ipsJson = JSON.stringify(ips)
        }
        await api.updateDomain(domainId.value, {
          readonly_mode_enabled: enable,
          allowed_mutation_ips: ipsJson,
        })
        await reloadDomain()
        showReadonlyForm.value = false
        store.showNotification(
          enable ? 'Modo solo-lectura activado' : 'Modo solo-lectura desactivado',
          enable ? 'warning' : 'success'
        )
      } catch (e) {
        store.showNotification('Error: ' + e.message, 'danger')
      } finally {
        readonlySaving.value = false
      }
    }

    // ── HTTP/3 (QUIC) ───────────────────────────────────────────────────────
    const http3Saving = ref(false)

    const toggleHttp3 = async () => {
      http3Saving.value = true
      try {
        const enable = !domain.value?.http3_enabled
        await api.updateDomain(domainId.value, { http3_enabled: enable })
        await reloadDomain()
        store.showNotification(
          enable ? 'HTTP/3 activado — recuerda abrir el puerto UDP 443 en el firewall' : 'HTTP/3 desactivado',
          enable ? 'success' : 'warning'
        )
      } catch (e) {
        store.showNotification('Error: ' + e.message, 'danger')
      } finally {
        http3Saving.value = false
      }
    }

    // ── Headers HTTP de seguridad ───────────────────────────────────────────
    const secHeadersSaving = ref(false)

    const toggleSecurityHeaders = async () => {
      secHeadersSaving.value = true
      try {
        const enable = !domain.value?.security_headers_enabled
        await api.updateDomain(domainId.value, { security_headers_enabled: enable })
        await reloadDomain()
        store.showNotification(
          enable ? 'Headers de seguridad activados' : 'Headers de seguridad desactivados',
          enable ? 'success' : 'warning'
        )
      } catch (e) {
        store.showNotification('Error: ' + e.message, 'danger')
      } finally {
        secHeadersSaving.value = false
      }
    }

    onMounted(async () => {
      await loadDomain()
      try {
        const d = await api.getPHPVersions()
        phpVersions.value = d?.versions?.length ? d.versions : ['8.2']
        deprecatedPhp.value = d?.deprecated || []
      }
      catch { phpVersions.value = ['7.4', '8.0', '8.1', '8.2', '8.3', '8.4'] }
      if (domain.value) { loadDisk(); loadPhp(); loadLogs(); loadSslState(); loadDetectedApp(); if (!domain.value.mail_dns_only) loadResDay() }
    })

    return {
      domain, loading, tab, tabList, phpVersions, deprecatedPhp, reloadDomain,
      sslActive,
      wpAttack, wpAttackBusy, protectFromBanner,
      formatMB, formatDate, formatDateTime,
      disk, diskLoading, loadDisk,
      cacheSaving, toggleCache, purgeCache,
      phpLoading, phpSaving, phpDirectives, phpDefaults, phpForm, phpHasPool, savePhp, changePHP,
      fpmLoaded, fpmSaving, fpmAdvanced, fpmPresets, fpmCaps, fpmPreset, fpmManual,
      redisLoaded, redisSaving, redisEnabled, redisMaxMemory, redisStatus, isLaravelDomain,
      redisMemoryOptions, saveRedis,
      selectFpmPreset, fpmEffectiveChildren, fpmEstimatedRamMb, saveFpm,
      logTab, logLines, logsLoading, logsData, loadLogs, switchLog,
      logSearch, filteredLogLines, logLineClass, highlightLog,
      downloading, downloadLabel, downloadSite, suspend, unsuspend, remove, removing, goFiles,
      advNginx, advApache, advSaving, advError, saveCustomConfig, canEditAdv, showApacheField, showMailLink,
      templates, tplSelected, tplApplying, tplError, templateCategories, tplPreview, tplPhp, applyTemplate,
      serverIps, ipv4Sel, ipv4Saving, saveIpv4,
      redirForm, redirSaving, redirError, redirChanged, saveRedirect,
      rlPresets, rlForm, rlSaving, rlChanged, saveRateLimit,
      hardeningSaving, toggleHardening,
      aliases, aliasData, aliasLoaded, aliasBusy, aliasNew, aliasNewMode, aliasExample,
      hlTypes, hlForm, hlAllowText, hlSaving, hlError, hlChanged, saveHotlink,
      mw, mwScanning, mwBusy, mwOpen, mwOpenHigh, mwScan, mwAct,
      acc, accForm, accAllowText, accBlockText, accSaving, accError, accModes, accActive, accChanged,
      accHasMyIp, addMyIp, countryName, saveAccess,
      res, resRange, resLoading, resError, setResRange, resDay, resCpu, resMem, resHasData, fmtResMB, fmtCpuTime,
      addAlias, setAliasMode, removeAlias, retryAliasSsl, createAliasDns,
      showNginxEx, showApacheEx, nginxExamples, apacheExamples, insertExample,
      authEnabled, authMode, authModes, authFolders, authUser, authPass, authSaving, authError, saveHttpauth,
      statsUrl, statsLoading, statsError, loadStats,
      appForm, installing, installResult, doInstallApp, appNeedsAdmin, appNeedsEmail, wpLocales,
      detectedApp, appLabel,
      git, gitDeployments, gitLoading, gitSaving, gitDeploying, gitKeyGen, gitRolling, gitForm, saveGitSettings, gitWebhookUrl,
      loadGit, genKey, doSetup, doDeploy, doRollback, doDisableGit, copyText,
      showReadonlyForm, readonlyIps, readonlySaving, saveReadonlyMode, editReadonlyIps,
      domainKnownBots, domainCustomBots, botsLoading, botsSaving, saveDomainBots, toggleBotEnabled,
      secHeadersSaving, toggleSecurityHeaders,
      http3Saving, toggleHttp3,
    }
  },
}
</script>

<style scoped>
.domain-detail { max-width: var(--content-max); margin: 0 auto; display: flex; flex-direction: column; gap: var(--sp-5); }

.dd-head { display: flex; align-items: flex-start; justify-content: space-between; gap: var(--sp-4); flex-wrap: wrap; }
/* Banner de aviso de ataque WordPress (cabecera, visible en cualquier pestaña) */
.dd-attack { display:flex; align-items:center; gap:var(--sp-3); margin: var(--sp-4) 0;
  padding: var(--sp-3) var(--sp-4);
  border:1px solid color-mix(in srgb, var(--danger) 50%, var(--border));
  background: color-mix(in srgb, var(--danger) 10%, transparent);
  border-radius: var(--radius-md, 10px); }
.dd-attack__icon { color: var(--danger); font-size:1.5rem; line-height:1; }
.dd-attack__body { flex:1; }
.dd-attack__body strong { color: var(--danger); }
.dd-attack__body p { margin:.25rem 0 0; font-size:.88rem; color: var(--text); }
.dd-attack__body code { background: var(--surface-inset); padding:.05rem .3rem; border-radius:4px; font-size:.82rem; }
.dd-head__left { display: flex; align-items: center; gap: var(--sp-3); }
.dd-back { width: 38px; height: 38px; display: grid; place-items: center; border: 1px solid var(--border); border-radius: var(--r-md); color: var(--text-secondary); text-decoration: none; transition: all var(--t-fast); flex-shrink: 0; }
.dd-back:hover { background: var(--surface-inset); color: var(--text); }
.dd-title { margin: 0; font-size: var(--fs-2xl); font-weight: var(--fw-bold); letter-spacing: -.02em; color: var(--text); display: flex; align-items: center; gap: var(--sp-2); }
.dd-title .bi { color: var(--color-primary); }
.dd-sub { margin: var(--sp-1) 0 0; display: flex; align-items: center; gap: var(--sp-2); color: var(--text-secondary); }
.dd-sub__sep { color: var(--text-muted); }
.dd-head__actions { display: flex; gap: var(--sp-2); flex-wrap: wrap; }
.mono { font-family: var(--font-mono); }
.dd-muted { color: var(--text-muted); font-size: var(--fs-sm); margin: 0 0 var(--sp-3); }
.dd-field { margin-bottom: var(--sp-3); }
.dd-field > label { display: block; font-size: var(--fs-sm); font-weight: 500; margin-bottom: 4px; color: var(--text-secondary); }
.dd-kv { display: grid; grid-template-columns: repeat(auto-fit, minmax(220px, 1fr)); gap: var(--sp-3); }
.dd-kv > div > span { display: block; font-size: var(--fs-sm); color: var(--text-muted); margin-bottom: 2px; }
.dd-php { font-weight: var(--fw-semibold); color: var(--text); }

.dd-grid { display: grid; grid-template-columns: repeat(3, 1fr); gap: var(--sp-4); align-items: start; }
.dd-span2 { grid-column: span 2; }

.kv { display: flex; flex-direction: column; }
.kv__row { display: flex; justify-content: space-between; gap: var(--sp-3); padding: 7px 0; border-bottom: 1px solid var(--border); }
.kv__row:last-child { border-bottom: none; }
.kv__k { color: var(--text-muted); font-size: var(--fs-sm); }
.kv__v { color: var(--text); font-size: var(--fs-sm); font-weight: var(--fw-medium); text-align: right; word-break: break-all; }
.kv__link { margin-left: var(--sp-2); font-weight: var(--fw-normal, 400); color: var(--color-primary); text-decoration: none; }
.kv__link:hover { text-decoration: underline; }
/* Dominios alias (pestaña Alias) */
.alias-list { display: flex; flex-direction: column; border: 1px solid var(--border); border-radius: var(--radius-md, 10px); margin-bottom: var(--sp-3); }
.alias-row { display: grid; grid-template-columns: 1fr 240px auto; gap: var(--sp-3); align-items: center; padding: var(--sp-2) var(--sp-3); border-bottom: 1px solid var(--border); }
.alias-row:last-child { border-bottom: none; }
.alias-row__name { display: flex; align-items: center; gap: var(--sp-2); flex-wrap: wrap; min-width: 0; }
.alias-add { display: grid; grid-template-columns: 1fr 220px auto; gap: var(--sp-2); align-items: center; }
.alias-dns { margin-top: var(--sp-3); }
@media (max-width: 680px) { .alias-row, .alias-add { grid-template-columns: 1fr; } }
/* Consumo de CPU/RAM (pestaña Consumo) */
.res-range { display: inline-flex; border: 1px solid var(--border); border-radius: var(--r-sm, 6px); overflow: hidden; }
.res-range__btn { background: transparent; border: 0; padding: .25rem .65rem; font-size: .78rem; color: var(--text-secondary); cursor: pointer; }
.res-range__btn + .res-range__btn { border-left: 1px solid var(--border); }
.res-range__btn--active { background: var(--ac-soft); color: var(--ac); font-weight: 600; }
.res-alert { display: flex; gap: .6rem; align-items: flex-start; padding: var(--sp-3); margin-bottom: var(--sp-4);
  background: var(--warning-bg); border: 1px solid var(--warning-border); border-radius: var(--r-md, 10px); font-size: .875rem; }
.res-alert > i { color: var(--warning); margin-top: .1rem; }
.res-stats { display: grid; grid-template-columns: repeat(4, 1fr); gap: var(--sp-3); margin-bottom: var(--sp-4); }
.res-stat { display: flex; flex-direction: column; gap: .15rem; padding: var(--sp-3); background: var(--surface-2);
  border: 1px solid var(--border); border-radius: var(--r-md, 10px); min-width: 0; }
.res-stat > span { font-size: .75rem; color: var(--text-muted); }
.res-stat > strong { font-size: 1rem; font-variant-numeric: tabular-nums; }
.res-stat > small { font-size: .72rem; color: var(--text-muted); }
.res-warn { color: var(--warning); }
.res-charts { display: grid; grid-template-columns: 1fr 1fr; gap: var(--sp-3); }
@media (max-width: 900px) { .res-stats { grid-template-columns: repeat(2, 1fr); } }
@media (max-width: 680px) { .res-stats, .res-charts { grid-template-columns: 1fr; } }
/* Escaneo de malware (pestaña Protección) */
.mw-last { font-size: .82rem; }
.mw-progress { display: flex; flex-direction: column; gap: 6px; }
.mw-progress__head { display: flex; align-items: center; gap: .5rem; }
.mw-progress__head strong { margin-left: auto; color: var(--color-primary); font-variant-numeric: tabular-nums; }
.mw-progress__bar { display: block; height: 6px; border-radius: 999px; background: var(--surface-2); border: 1px solid var(--border); overflow: hidden; }
.mw-progress__fill { display: block; height: 100%; border-radius: 999px; background: var(--color-primary); transition: width .8s ease; }
.mw-err { color: var(--danger); }
.mw-item { border: 1px solid var(--border); border-radius: var(--r-md, 10px); padding: var(--sp-3); margin-top: var(--sp-2); }
.mw-item.mw-quarantined, .mw-item.mw-ignored { opacity: .7; }
.mw-head { display: flex; gap: .5rem; align-items: center; flex-wrap: wrap; }
.mw-sev { font-size: .7rem; font-weight: 700; text-transform: uppercase; padding: .1rem .45rem; border-radius: 999px; }
.mw-sev.is-high { background: var(--danger-bg); color: var(--danger); border: 1px solid var(--danger-border); }
.mw-sev.is-med { background: var(--warning-bg); color: var(--warning); border: 1px solid var(--warning-border); }
.mw-path { font-size: .82rem; word-break: break-all; }
.mw-tag { font-size: .72rem; color: var(--text-muted); }
.mw-rules { margin: .4rem 0 0; padding-left: 1.1rem; font-size: .82rem; }
.mw-snippet { margin: .4rem 0 0; padding: .45rem .6rem; background: var(--surface-inset); border-radius: var(--r-sm, 6px);
  font-size: .72rem; white-space: pre-wrap; word-break: break-all; max-height: 7rem; overflow: auto; }
.mw-actions { display: flex; gap: var(--sp-2); align-items: center; flex-wrap: wrap; margin-top: .5rem; }
/* Hotlinking (pestaña Protección) */
.hl-types { display: grid; grid-template-columns: repeat(3, 1fr); gap: var(--sp-2); margin: var(--sp-3) 0; }
@media (max-width: 760px) { .hl-types { grid-template-columns: 1fr; } }
/* Contraseña por carpetas (pestaña Protección) */
.auth-folders { display: flex; flex-direction: column; gap: var(--sp-2); align-items: flex-start; margin-top: var(--sp-3); }
.auth-folder { display: grid; grid-template-columns: 1.3fr 1fr 1fr auto; gap: var(--sp-2); align-items: end; width: 100%; }
@media (max-width: 760px) { .auth-folder { grid-template-columns: 1fr; } }
/* Acceso por país/IP (pestaña Protección) */
.acc-me { display: inline-flex; align-items: center; gap: .4rem; font-size: .85rem; color: var(--text-secondary);
  padding: .35rem .65rem; background: var(--surface-2); border-radius: var(--r-sm, 6px); margin-bottom: var(--sp-4); }
.acc-sec { padding: var(--sp-4) 0; border-top: 1px solid var(--border); }
.acc-title { display: block; font-size: .9rem; font-weight: var(--fw-semibold, 600); margin: 0 0 var(--sp-2); }
.acc-modes { display: grid; grid-template-columns: repeat(3, 1fr); gap: var(--sp-2); margin-bottom: var(--sp-3); }
.acc-mode { display: flex; gap: .5rem; align-items: flex-start; padding: var(--sp-3); border: 1px solid var(--border);
  border-radius: var(--r-md, 10px); cursor: pointer; }
.acc-mode.on { border-color: var(--ac); background: var(--ac-soft); }
.acc-mode input { margin-top: .2rem; }
.acc-mode span { display: flex; flex-direction: column; gap: .1rem; font-size: .85rem; }
.acc-mode small { color: var(--text-muted); font-size: .75rem; }
.acc-hint { margin-top: var(--sp-2); font-size: .8rem; }
.acc-ips { display: grid; grid-template-columns: 1fr 1fr; gap: var(--sp-4); }
.acc-ips label { display: flex; flex-direction: column; gap: .35rem; align-items: flex-start; }
.acc-ips textarea { width: 100%; resize: vertical; }
@media (max-width: 760px) { .acc-modes, .acc-ips { grid-template-columns: 1fr; } }
/* Límite de peticiones por IP (pestaña Protección) */
.rl-tips { margin: 0 0 var(--sp-4); padding-left: 1.1rem; display: flex; flex-direction: column; gap: .35rem; }
.rl-presets { display: grid; grid-template-columns: repeat(3, 1fr); gap: var(--sp-3); margin-bottom: var(--sp-4); }
@media (max-width: 760px) { .rl-presets { grid-template-columns: 1fr; } }
.rl-preset { display: flex; flex-direction: column; gap: 2px; text-align: left; padding: var(--sp-3);
  border: 1px solid var(--border); border-radius: var(--radius-md, 10px); background: var(--surface-2);
  color: var(--text); cursor: pointer; transition: border-color .15s, background .15s; }
.rl-preset:hover { border-color: var(--border-strong); }
.rl-preset.on { border-color: var(--color-primary); background: color-mix(in srgb, var(--color-primary) 12%, var(--surface-2)); }
.rl-preset span { font-size: var(--fs-sm); font-family: var(--font-mono); }
.rl-preset small { color: var(--text-muted); font-size: var(--fs-xs); }
.rl-fields { display: grid; grid-template-columns: repeat(2, minmax(0, 220px)); gap: var(--sp-3); margin: var(--sp-3) 0; }
.rl-fields label { display: flex; flex-direction: column; gap: 4px; font-size: var(--fs-sm); color: var(--text-muted); }
.kv__tag { margin-left: var(--sp-2); font-weight: var(--fw-normal, 400); color: var(--text-muted); font-size: var(--fs-xs); }

.dd-actions-row { display: flex; gap: var(--sp-2); }
.quick-col { display: flex; flex-direction: column; gap: var(--sp-2); }

/* Autoinstalador */
.app-install { display: flex; flex-direction: column; gap: var(--sp-3); }
.app-install__row { display: grid; grid-template-columns: 1fr 1fr; gap: var(--sp-3); }
.app-field { display: flex; flex-direction: column; gap: 4px; }
.app-field > span { font-size: var(--fs-sm); color: var(--text-secondary); font-weight: var(--fw-medium); }
.app-install__foot { display: flex; align-items: center; justify-content: space-between; gap: var(--sp-3); flex-wrap: wrap; }
.app-result { border-top: 1px solid var(--border); padding-top: var(--sp-3); display: flex; flex-direction: column; gap: 6px; }
.app-result__title { margin: 0 0 var(--sp-2); color: var(--success); font-weight: var(--fw-semibold); display: flex; align-items: center; gap: 6px; }
.app-result__row { display: flex; gap: var(--sp-3); font-size: var(--fs-sm); }
.app-result__row > span:first-child { min-width: 70px; color: var(--text-muted); }
@media (max-width: 680px) { .app-install__row { grid-template-columns: 1fr; } }
.app-detected { display: flex; align-items: flex-start; gap: var(--sp-3); }
.app-detected__icon { font-size: 1.8rem; color: var(--accent); }
.app-detected__title { margin: 0 0 4px; font-weight: var(--fw-semibold); }

.disk-grid { display: grid; grid-template-columns: repeat(3, 1fr); gap: var(--sp-3); }
.disk-item { background: var(--surface-inset); border-radius: var(--r-md); padding: var(--sp-3) var(--sp-4); }
.disk-k { display: block; font-size: var(--fs-sm); color: var(--text-muted); }
.disk-v { font-size: var(--fs-lg); font-weight: var(--fw-bold); color: var(--text); }
.res-day { margin-top: var(--sp-3); }
.res-day-link { margin-top: var(--sp-3); }

/* select / input */
.svq-select, .svq-input {
  height: 38px; padding: 0 var(--sp-3); width: 100%;
  background: var(--surface); color: var(--text);
  border: 1px solid var(--border-strong); border-radius: var(--r-md); font-size: var(--fs-base);
}
.svq-select { cursor: pointer; }
.svq-select--sm { height: 32px; width: auto; font-size: var(--fs-sm); }
.svq-input:focus, .svq-select:focus { outline: none; border-color: var(--color-primary); box-shadow: var(--shadow-focus); }

/* Tab Avanzado — directivas personalizadas */
.adv-field { margin-bottom: var(--sp-4); }
.adv-label { display: flex; align-items: center; gap: 6px; font-weight: var(--fw-medium); margin-bottom: 6px; }
.adv-label .bi { color: var(--svq-orange); }
.adv-textarea { height: auto; padding: var(--sp-3); line-height: 1.5; resize: vertical; }
.adv-actions { display: flex; align-items: center; gap: var(--sp-3); flex-wrap: wrap; }
.adv-error { color: var(--danger); font-size: var(--fs-sm); margin-bottom: var(--sp-3); display: flex; align-items: center; gap: 6px; white-space: pre-wrap; }
.adv-toggle { margin-top: 6px; background: none; border: none; color: var(--color-primary); cursor: pointer; font-size: var(--fs-sm); display: inline-flex; align-items: center; gap: 4px; padding: 0; }
.adv-toggle:hover { text-decoration: underline; }
.adv-examples { margin-top: var(--sp-3); display: flex; flex-direction: column; gap: var(--sp-2); }
.adv-example { border: 1px solid var(--border); border-radius: var(--r-md); overflow: hidden; background: var(--surface-inset); }
.adv-example__head { display: flex; align-items: center; justify-content: space-between; gap: var(--sp-2); padding: 6px var(--sp-3); border-bottom: 1px solid var(--border); }
.adv-example__title { font-size: var(--fs-sm); font-weight: var(--fw-medium); }
.adv-example__btn { background: none; border: 1px solid var(--border-strong); border-radius: var(--r-sm); padding: 2px 8px; font-size: var(--fs-xs); cursor: pointer; color: var(--color-primary); display: inline-flex; align-items: center; gap: 3px; white-space: nowrap; }
.adv-example__btn:hover { background: var(--surface); }
.adv-example__code { margin: 0; padding: var(--sp-3); font-size: 12px; line-height: 1.45; white-space: pre; overflow-x: auto; color: var(--text); }
.adv-switch { display: inline-flex; align-items: center; gap: 8px; font-weight: var(--fw-medium); cursor: pointer; }

/* Estadísticas (GoAccess) */
.stats-state { display: flex; align-items: center; gap: .5rem; padding: var(--sp-4) 0; color: var(--text-muted); }
.stats-state--err { color: var(--danger); }
.stats-frame { width: 100%; height: 75vh; border: 1px solid var(--border); border-radius: var(--r-md); background: #fff; }

/* PHP table */
.php-table { display: flex; flex-direction: column; border: 1px solid var(--border); border-radius: var(--r-md); overflow: hidden; }
.php-row { display: grid; grid-template-columns: 1.4fr 1fr 0.8fr; gap: var(--sp-3); align-items: center; padding: var(--sp-3) var(--sp-4); border-bottom: 1px solid var(--border); }
.php-row:last-child { border-bottom: none; }
.php-row--head { background: var(--surface-inset); font-size: var(--fs-xs); text-transform: uppercase; letter-spacing: .05em; color: var(--text-muted); font-weight: var(--fw-semibold); }
.php-label { font-size: var(--fs-sm); color: var(--text); }
.php-code { font-size: var(--fs-xs); color: var(--text-muted); font-family: var(--font-mono); }
.php-server { font-size: var(--fs-sm); color: var(--text-muted); }
.dd-form-foot { display: flex; align-items: center; justify-content: space-between; gap: var(--sp-3); margin-top: var(--sp-4); }

/* PHP-FPM tuning */
.fpm-presets { display: grid; grid-template-columns: repeat(3, 1fr); gap: var(--sp-3); margin: 0 0 var(--sp-4); }
@media (max-width: 640px) { .fpm-presets { grid-template-columns: 1fr; } }
.fpm-preset { text-align: left; display: flex; flex-direction: column; gap: 4px; padding: var(--sp-3) var(--sp-4); border: 1px solid var(--border); border-radius: var(--r-md); background: var(--surface); cursor: pointer; transition: all .15s; }
.fpm-preset:hover { border-color: var(--accent); }
.fpm-preset.is-active { border-color: var(--accent); background: var(--accent-soft, rgba(99,102,241,.08)); box-shadow: 0 0 0 1px var(--accent) inset; }
.fpm-preset-name { font-size: var(--fs-sm); font-weight: var(--fw-semibold); color: var(--text); }
.fpm-preset-desc { font-size: var(--fs-xs); color: var(--text-muted); line-height: 1.35; }
.fpm-advanced-toggle { background: none; border: none; color: var(--text-secondary); font-size: var(--fs-sm); cursor: pointer; display: inline-flex; align-items: center; gap: 6px; padding: var(--sp-2) 0; }
.fpm-advanced-toggle:hover { color: var(--text); }
.fpm-manual { display: grid; grid-template-columns: repeat(2, 1fr); gap: var(--sp-3) var(--sp-4); padding: var(--sp-3) 0; }
@media (max-width: 640px) { .fpm-manual { grid-template-columns: 1fr; } }
.fpm-field { display: flex; flex-direction: column; gap: 4px; }
.fpm-field label { font-size: var(--fs-xs); color: var(--text-secondary); font-weight: var(--fw-medium); }
.fpm-field small { font-size: var(--fs-xs); color: var(--text-muted); }

/* Logs */
.logs-controls { display: flex; align-items: center; gap: var(--sp-2); }
.seg { display: inline-flex; background: var(--surface-inset); border: 1px solid var(--border); border-radius: var(--r-md); padding: 2px; }
.seg button { border: none; background: transparent; color: var(--text-muted); padding: 4px 12px; border-radius: var(--r-sm); cursor: pointer; font-size: var(--fs-sm); font-family: var(--font-mono); }
.seg button.active { background: var(--surface); color: var(--color-primary); box-shadow: var(--shadow-xs); }
.icon-act { width: 32px; height: 32px; border: 1px solid var(--border); background: var(--surface); border-radius: var(--r-sm); color: var(--text-secondary); cursor: pointer; }
.icon-act:hover { background: var(--surface-inset); color: var(--text); }
.logs-search-bar {
  display: flex; align-items: center; gap: var(--sp-2);
  padding: var(--sp-2) var(--sp-4);
  border-bottom: 1px solid var(--border);
  background: var(--surface-2);
}
.logs-search-icon { color: var(--text-muted); font-size: 13px; flex-shrink: 0; }
.logs-search-input {
  flex: 1; background: transparent; border: none; outline: none;
  font-size: var(--fs-sm); color: var(--text-primary); font-family: var(--font-mono);
}
.logs-match-count { font-size: var(--fs-xs); color: var(--text-muted); white-space: nowrap; }
.logs-search-clear {
  background: none; border: none; cursor: pointer; color: var(--text-muted); padding: 0 2px;
  line-height: 1; font-size: 14px;
}
.logs-search-clear:hover { color: var(--text-primary); }

.logs-meta { padding: var(--sp-2) var(--sp-5); font-size: var(--fs-sm); color: var(--text-muted); border-bottom: 1px solid var(--border); }
.logs-pre {
  margin: 0;
  background: var(--surface-inset);
  font-family: var(--font-mono); font-size: 12px; line-height: 1.6;
  max-height: 60vh; overflow: auto;
}
.log-line {
  padding: 1px var(--sp-5); white-space: pre-wrap; word-break: break-all;
  border-left: 2px solid transparent;
}
.log-line:hover { background: color-mix(in srgb, var(--accent) 4%, transparent); }
.log-error { color: #f87171; border-left-color: #f87171; background: color-mix(in srgb, #f87171 5%, transparent); }
.log-warn  { color: #fb923c; border-left-color: #fb923c; background: color-mix(in srgb, #fb923c 5%, transparent); }
.log-ok    { color: var(--text-secondary); }
.log-mark  { background: #fef08a; color: #1a1a1a; border-radius: 2px; padding: 0 1px; }

@media (max-width: 1000px) { .dd-grid { grid-template-columns: 1fr 1fr; } .dd-span2 { grid-column: span 2; } }
@media (max-width: 680px) { .dd-grid { grid-template-columns: 1fr; } .dd-span2 { grid-column: auto; } .disk-grid { grid-template-columns: 1fr; } }

/* Bot cards styling */
.bot-card-active { border-color: var(--danger); background: color-mix(in srgb, var(--danger) 8%, var(--surface-2)); }
.bot-card-global { opacity: 0.6; }
.bot-btn-delete {
  padding: .5rem; border: 1px solid var(--border); border-radius: var(--radius-sm);
  background: var(--surface); color: var(--danger); cursor: pointer; transition: all .15s;
}
.bot-btn-delete:hover { background: var(--danger); color: #fff; }
.bot-btn-add {
  align-self: flex-start; padding: .5rem 1rem; border: 1px solid var(--border);
  border-radius: var(--radius-sm); background: var(--surface); color: var(--text);
  cursor: pointer; font-size: .85rem; font-weight: 500; transition: all .15s;
}
.bot-btn-add:hover { background: var(--accent); color: #fff; border-color: var(--accent); }
</style>
