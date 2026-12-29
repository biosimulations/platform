import assert from 'node:assert/strict'
import { test } from 'node:test'
import { readFileSync } from 'node:fs'
import vm from 'node:vm'
import { createFetch } from 'ofetch'
import ts from 'typescript'
import { isPlatformApiRequest, isSignInRequired } from '../app/utils/api-auth.ts'

const api = 'https://api.biosim.example/api/v1'
const page = 'https://biosim.example'

// The simulators pages and the verify-model run precheck call these Platform routes
const publicReads = [
  `${api}/simulators/latest`,
  `${api}/simulators/vcell/latest?include_tests=true`,
  `${api}/ontologies/EDAM`,
  `${api}/verify/runs/precheck?biosimulations_run_ids=a&biosimulations_run_ids=b`
]

test('only the configured API origin and path receive its token', () => {
  for (const request of [api, `${api}/me`, new Request(`${api}/me`), ...publicReads]) {
    assert.equal(isPlatformApiRequest(request, undefined, api, page), true)
  }
  for (const request of [
    'https://compose.example/simulation/run',
    'https://tenant.auth0.com/dbconnections/change_password',
    'https://legacy.example/projects',
    // The legacy upstreams the Platform API now reads server-side never see the token
    'https://api.biosimulators.org/simulators/latest',
    'https://api.biosimulations.org/runs/67817a2e1f52f47f628af971',
    'https://simdata.api.biosimulations.org/datasets/67817a2e1f52f47f628af971/metadata',
    'https://api.biosim.example.evil.test/api/v1/me',
    'https://api.biosim.example/api/v10/me',
    'https://api.biosim.example/api/v1/../../other',
    '//evil.test/api/v1/me', '/api/v1/me',
    'https://user:password@api.biosim.example/api/v1/me'
  ]) assert.equal(isPlatformApiRequest(request, undefined, api, page), false)
})

test('baseURL resolution follows ofetch and absolute destinations override it', () => {
  assert.equal(isPlatformApiRequest('/me', api, api, page), true)
  assert.equal(isPlatformApiRequest('me', api, api, page), true)
  assert.equal(isPlatformApiRequest('https://evil.test/me', api, api, page), false)
  assert.equal(isPlatformApiRequest('//evil.test/me', api, api, page), false)
  assert.equal(isPlatformApiRequest(new Request('https://evil.test/me'), api, api, page), false)
  assert.equal(isPlatformApiRequest('/api/v1/me', undefined, '/api/v1', page), true)
})

test('missing or malformed configuration fails closed', () => {
  for (const config of [undefined, '', 'https://[invalid', 'file:///api']) {
    assert.equal(isPlatformApiRequest('/me', undefined, config, page), false)
  }
})

const currentPage = '/utilities/verify-model?tab=omex#results'

// Runs the real plugin source with its imports stubbed. Returns its onRequest hook, the $fetch it
// installs (real ofetch over a network that records what is sent), and what it did to the page.
function loadPlugin(auth0) {
  const plugin = { sent: [], redirects: [], logged: [] }
  const listeners = {}
  const network = createFetch({
    Headers,
    fetch: async (url, options) => {
      plugin.sent.push({ url, authorization: new Headers(options.headers).get('Authorization') })
      return new Response('{"ok":true}', { headers: { 'content-type': 'application/json' } })
    }
  })
  const source = readFileSync(new URL('../app/plugins/auth0.client.ts', import.meta.url), 'utf8')
    .replace(/^import .*$/gm, '')
    .replace('export default ', '')
  const context = {
    createAuth0: () => ({
      loginWithRedirect: async (options) => {
        plugin.redirects.push(options.appState.target)
      },
      ...auth0
    }),
    isPlatformApiRequest,
    isSignInRequired,
    // Stands in for @vueuse/core's until() on the plain-object refs used here
    until: ref => ({
      toBe: value => new Promise((resolve) => {
        const check = () => (ref.value === value ? resolve() : setTimeout(check, 0))
        check()
      })
    }),
    defineNuxtPlugin: setup => setup({ vueApp: { use() {} } }),
    useRuntimeConfig: () => ({ public: { api_url: api, auth0Audience: 'https://api.biosimulations.org' } }),
    useRouter: () => ({ currentRoute: { value: { fullPath: currentPage } } }),
    window: { location: { origin: page }, addEventListener: (type, listener) => { listeners[type] = listener } },
    console: { error: (...args) => plugin.logged.push(args) },
    Headers,
    $fetch: {
      create: (options) => {
        plugin.hook = options.onRequest
        return network.create(options)
      }
    }
  }
  vm.runInNewContext(ts.transpileModule(source, { compilerOptions: { target: ts.ScriptTarget.ES2022 } }).outputText, context)
  plugin.$fetch = context.$fetch
  plugin.pageshow = persisted => listeners.pageshow({ persisted })
  return plugin
}

const loadPluginHook = auth0 => loadPlugin(auth0).hook

// A signed-in user whose next token request ends the way `getToken` does
const signedInWith = getToken => ({
  isLoading: { value: false },
  isAuthenticated: { value: true },
  getAccessTokenSilently: getToken
})

// The shape of auth0-spa-js's GenericError
const auth0Error = (error, description = error) => Object.assign(new Error(description), { error })

const verifyUpload = `${api}/verify/omex`
const sessionExpired = { message: /session has expired/ }
const signInUnconfirmed = { message: /sign-in could not be confirmed/ }

test('the actual plugin attaches the right token only to Platform requests', async () => {
  let tokenCalls = 0
  const auth0 = {
    isLoading: { value: false },
    isAuthenticated: { value: true },
    async getAccessTokenSilently(options) {
      assert.equal(options.authorizationParams.audience, 'https://api.biosimulations.org')
      tokenCalls++
      return 'test-token'
    }
  }
  const hook = loadPluginHook(auth0)
  const options = {}
  await hook({ request: `${api}/me`, options })
  assert.equal(options.headers.get('Authorization'), 'Bearer test-token')
  assert.equal(options.credentials, 'include')
  const external = {}
  await hook({ request: 'https://compose.example/simulation/run', options: external })
  assert.deepEqual(external, {})
  // Public reads (credentials: 'omit') resolve no identity on the server, so they get no
  // token and keep their credentials setting
  for (const request of publicReads) {
    const read = { credentials: 'omit' }
    await hook({ request, options: read })
    assert.deepEqual(read, { credentials: 'omit' })
  }
  assert.equal(tokenCalls, 1)
  const explicit = { headers: new Headers({ Authorization: 'Bearer explicit' }) }
  await hook({ request: `${api}/me`, options: explicit })
  assert.equal(explicit.headers.get('Authorization'), 'Bearer explicit')
})

test('a visitor who never signed in stays anonymous and is not asked for a token', async () => {
  const plugin = loadPlugin({
    isLoading: { value: false },
    isAuthenticated: { value: false },
    getAccessTokenSilently: () => assert.fail('no token should be requested')
  })
  await plugin.$fetch(verifyUpload, { method: 'POST' })
  assert.deepEqual(plugin.sent, [{ url: verifyUpload, authorization: null }])
  assert.deepEqual(plugin.redirects, [])
})

test('Platform requests made while Auth0 restores the session wait for it', async () => {
  const auth0 = {
    isLoading: { value: true },
    isAuthenticated: { value: false },
    async getAccessTokenSilently() {
      return 'restored-token'
    }
  }
  const hook = loadPluginHook(auth0)
  const options = {}
  let settled = false
  const pending = hook({ request: `${api}/verify/abc`, options }).then(() => {
    settled = true
  })
  await new Promise(resolve => setTimeout(resolve, 10))
  assert.equal(settled, false)
  auth0.isAuthenticated.value = true
  auth0.isLoading.value = false
  await pending
  assert.equal(options.headers.get('Authorization'), 'Bearer restored-token')

  // Other destinations are not held up by Auth0
  auth0.isLoading.value = true
  const external = {}
  await hook({ request: 'https://legacy.example/runs/1', options: external })
  assert.deepEqual(external, {})

  // Neither are public Platform reads: the simulators pages must not wait on Auth0
  for (const request of publicReads) {
    const read = { credentials: 'omit' }
    await hook({ request, options: read })
    assert.deepEqual(read, { credentials: 'omit' })
  }
})

test('a rejected token call stops the request and sends the user to sign in, then back here', async () => {
  for (const code of ['invalid_grant', 'login_required', 'missing_refresh_token', 'consent_required', 'interaction_required', 'mfa_required']) {
    const failure = auth0Error(code)
    const plugin = loadPlugin(signedInWith(async () => {
      throw failure
    }))
    await assert.rejects(plugin.$fetch(verifyUpload, { method: 'POST' }), { ...sessionExpired, cause: failure })
    assert.deepEqual(plugin.sent, [], code)
    assert.deepEqual(plugin.redirects, [currentPage], code)
    assert.ok(plugin.logged.flat().includes(failure), code)
  }
})

test('a network error stops the request with an error to show, without a new sign-in', async () => {
  for (const failure of [new TypeError('Failed to fetch'), auth0Error('timeout'), auth0Error('request_error')]) {
    let online = false
    const plugin = loadPlugin(signedInWith(async () => {
      if (!online) throw failure
      return 'recovered-token'
    }))
    await assert.rejects(plugin.$fetch(verifyUpload, { method: 'POST' }), { ...signInUnconfirmed, cause: failure })
    assert.deepEqual(plugin.sent, [])
    assert.deepEqual(plugin.redirects, [])
    assert.ok(plugin.logged.flat().includes(failure))

    online = true
    await plugin.$fetch(verifyUpload, { method: 'POST' })
    assert.deepEqual(plugin.sent, [{ url: verifyUpload, authorization: 'Bearer recovered-token' }])
  }
})

test('an empty token is a failure, never an anonymous request', async () => {
  for (const empty of [undefined, '']) {
    const plugin = loadPlugin(signedInWith(async () => empty))
    await assert.rejects(plugin.$fetch(verifyUpload, { method: 'POST' }), signInUnconfirmed)
    assert.deepEqual(plugin.sent, [])
    assert.deepEqual(plugin.redirects, [])
  }

  // auth0-spa-js returns undefined once it has ended the local session itself
  const auth0 = signedInWith(async () => {
    auth0.isAuthenticated.value = false
  })
  const plugin = loadPlugin(auth0)
  await assert.rejects(plugin.$fetch(verifyUpload, { method: 'POST' }), sessionExpired)
  assert.deepEqual(plugin.sent, [])
  assert.deepEqual(plugin.redirects, [currentPage])
})

test('requests after or alongside a dead session are not sent anonymously either', async () => {
  // auth0-spa-js clears its local session on login_required, so isAuthenticated turns false
  const auth0 = signedInWith(async () => {
    auth0.isAuthenticated.value = false
    throw auth0Error('login_required')
  })
  const plugin = loadPlugin(auth0)
  const submit = () => plugin.$fetch(verifyUpload, { method: 'POST' })
  const together = await Promise.allSettled([submit(), submit()])
  assert.deepEqual(together.map(result => result.status), ['rejected', 'rejected'])
  await assert.rejects(submit(), sessionExpired)
  assert.deepEqual(plugin.sent, [])
  assert.deepEqual(plugin.redirects, [currentPage])

  // Back from the Auth0 page to a restored copy of this one: signing in must be possible again
  plugin.pageshow(true)
  await assert.rejects(submit(), sessionExpired)
  assert.deepEqual(plugin.sent, [])
  assert.deepEqual(plugin.redirects, [currentPage, currentPage])
})

test('a sign-in redirect that cannot start still stops the request and can be retried', async () => {
  let attempts = 0
  const plugin = loadPlugin({
    ...signedInWith(async () => {
      throw auth0Error('invalid_grant')
    }),
    loginWithRedirect: async () => {
      attempts++
      throw new Error('crypto.subtle is unavailable')
    }
  })
  await assert.rejects(plugin.$fetch(verifyUpload, { method: 'POST' }), sessionExpired)
  await assert.rejects(plugin.$fetch(verifyUpload, { method: 'POST' }), sessionExpired)
  assert.equal(attempts, 2)
  assert.deepEqual(plugin.sent, [])
})

test('public reads are unaffected by a dead session', async () => {
  const plugin = loadPlugin(signedInWith(() => assert.fail('no token should be requested')))
  for (const request of publicReads) await plugin.$fetch(request, { credentials: 'omit' })
  assert.deepEqual(plugin.sent, publicReads.map(url => ({ url, authorization: null })))
  assert.deepEqual(plugin.redirects, [])
})
