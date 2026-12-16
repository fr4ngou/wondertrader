import assert from 'node:assert/strict'
import { mkdir, writeFile } from 'node:fs/promises'
import { join } from 'node:path'
import { chromium } from '@playwright/test'

const [origin, output] = process.argv.slice(2)
const password = process.env.GUANHENG_BROWSER_TEST_PASSWORD
if (!/^http:\/\/127\.0\.0\.1:\d+$/.test(origin ?? '') || !password || !output) {
  throw new Error('Use the local mock browser check launcher')
}

const routes = [
  ['总览', '/dashboard'], ['行情', '/market'], ['市场观察', '/observation'],
  ['策略', '/strategies'], ['回测', '/backtests'], ['账户', '/account'],
  ['交易记录', '/orders'], ['系统状态', '/operations'], ['系统管理', '/management'],
]
const sections = ['运行总览', '上游网关连接', '市场观察', '行情采集', 'WT 策略服务', '日志与诊断', '系统设置']

async function signIn(page, file) {
  await page.goto(origin + '/management')
  await page.getByRole('heading', { name: '登录观衡', exact: true }).waitFor()
  assert.equal((await page.request.get(origin + '/admin/api/status')).status(), 401)
  assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), 'Login page overflows')
  await page.screenshot({ path: join(output, file + '-login.png') })
  await page.getByLabel('用户名').fill('browser-test')
  await page.getByLabel('密码', { exact: true }).fill(password)
  await page.getByRole('button', { name: '登录', exact: true }).click()
  await page.getByRole('table', { name: '基础服务' }).waitFor()
  const session = (await page.context().cookies()).find(item => item.name === 'guanheng_user')
  assert(session?.httpOnly && session.sameSite === 'Strict')
  const denied = await page.evaluate(async () => (await fetch('/admin/api/config', {
    method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: '{}',
  })).status)
  assert.equal(denied, 403)
}

async function checkRoutes(page, profile) {
  const viewport = {}
  for (const [name, path] of routes) {
    const loaded = await page.goto(origin + path)
    assert.equal(loaded?.status(), 200)
    const nav = page.getByRole('navigation', { name: '主要工作区' })
    await nav.getByRole('link', { name, exact: true }).waitFor({ state: 'attached' })
    viewport[path] = await page.evaluate(() => ({
      viewport: innerWidth, pageWidth: document.documentElement.scrollWidth,
    }))
  }
  for (const section of sections) {
    const menu = page.getByRole('navigation', { name: '管理分组' })
    const link = menu.getByRole('link', { name: section, exact: true })
    await link.click()
    await link.and(page.locator('[aria-current="page"]')).waitFor()
  }
  await page.screenshot({ path: join(output, profile + '-management.png') })
  await page.getByRole('navigation', { name: '管理分组' }).getByRole('link', { name: '登录与安全' }).click()
  const security = page.getByRole('region', { name: '登录与安全' })
  await security.getByLabel('当前密码').click()
  await page.getByRole('heading', { name: '系统管理' }).click()
  assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), 'Login settings overflow')
  await page.screenshot({ path: join(output, profile + '-security.png') })
  return viewport
}

await mkdir(output, { recursive: true })
const browser = await chromium.launch({ channel: 'chrome' })
try {
  const desktop = await browser.newPage({ viewport: { width: 1440, height: 900 } })
  const phone = await browser.newPage({ viewport: { width: 390, height: 844 }, isMobile: true, hasTouch: true })
  desktop.setDefaultTimeout(12000)
  phone.setDefaultTimeout(12000)
  await signIn(desktop, 'desktop')
  const desktopRoutes = await checkRoutes(desktop, 'desktop')
  await signIn(phone, 'phone')
  const phoneRoutes = await checkRoutes(phone, 'phone')
  await phone.getByRole('button', { name: '退出全部设备', exact: true }).click()
  await phone.getByRole('heading', { name: '登录观衡', exact: true }).waitFor()
  await desktop.reload()
  await desktop.getByRole('heading', { name: '登录观衡', exact: true }).waitFor()
  const result = { login: true, anonymousRejected: true, csrfRejected: true, logoutAll: true,
    desktopRoutes, phoneRoutes, managementSections: sections.length + 1 }
  await writeFile(join(output, 'result.json'), JSON.stringify(result, null, 2) + '\n')
  console.log(JSON.stringify(result))
} finally {
  await browser.close()
}
