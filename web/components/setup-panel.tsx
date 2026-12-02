"use client"

import { useCallback, useEffect, useState, type FormEvent } from "react"
import { Check, Copy, LoaderCircle } from "lucide-react"

import { Button } from "@/components/ui/button"
import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from "@/components/ui/card"
import { Input } from "@/components/ui/input"
import { Label } from "@/components/ui/label"

const TOKEN_KEY = "telegram-mcp-token"

type SetupStatus = {
  state: "idle" | "pending" | "password" | "connected" | "connecting" | "error"
  detail: string
  qr_svg: string
}

class AuthRejected extends Error {}

export function SetupPanel() {
  const [token, setToken] = useState("")
  const [freshKey, setFreshKey] = useState("")
  const [mode, setMode] = useState<"loading" | "create" | "reveal" | "paste" | "app">("loading")
  const [status, setStatus] = useState<SetupStatus | null>(null)
  const [password, setPassword] = useState("")
  const [busy, setBusy] = useState(false)
  const [message, setMessage] = useState("")
  const [confirmReset, setConfirmReset] = useState(false)
  const [confirmForget, setConfirmForget] = useState(false)
  const [copied, setCopied] = useState(false)
  const [keyCopied, setKeyCopied] = useState(false)

  const loadStatus = useCallback(async (secret: string) => {
    const next = await request(secret, "/api/setup/status")
    setStatus(next)
    setMessage(next.detail)
    return next
  }, [])

  useEffect(() => {
    void (async () => {
      try {
        const response = await fetch("/api/setup/key", { cache: "no-store" })
        const body = (await response.json()) as { created?: boolean }
        const saved = sessionStorage.getItem(TOKEN_KEY) ?? ""
        if (!body.created) {
          setMode("create")
          return
        }
        if (!saved) {
          setMode("paste")
          return
        }
        setToken(saved)
        await loadStatus(saved)
        setMode("app")
      } catch {
        setMode("paste")
        setMessage("Сервер не отвечает.")
      }
    })()
  }, [loadStatus])

  useEffect(() => {
    if (mode !== "app" || !token || !status) return
    if (!["pending", "password", "connecting"].includes(status.state)) return
    const timer = window.setInterval(() => {
      void loadStatus(token).catch(() => {
        setMessage("Сервер не отвечает.")
      })
    }, 2000)
    return () => window.clearInterval(timer)
  }, [loadStatus, mode, status, token])

  async function generateKey() {
    setBusy(true)
    setMessage("")
    try {
      const response = await fetch("/api/setup/key", { method: "POST", cache: "no-store" })
      const body = (await response.json()) as { token?: string }
      if (!response.ok || !body.token) {
        setMode("paste")
        setMessage("Ключ уже создан. Вставь сохранённую копию.")
        return
      }
      setFreshKey(body.token)
      setToken(body.token)
      sessionStorage.setItem(TOKEN_KEY, body.token)
      setMode("reveal")
    } catch {
      setMessage("Сервер не отвечает.")
    } finally {
      setBusy(false)
    }
  }

  async function continueAfterSave() {
    setBusy(true)
    try {
      await loadStatus(token)
      setMode("app")
    } catch (error) {
      setMessage(errorText(error))
    } finally {
      setBusy(false)
    }
  }

  async function unlock(event: FormEvent) {
    event.preventDefault()
    const secret = token.trim()
    setBusy(true)
    setMessage("")
    try {
      await loadStatus(secret)
      sessionStorage.setItem(TOKEN_KEY, secret)
      setToken(secret)
      setMode("app")
    } catch (error) {
      setMessage(error instanceof AuthRejected ? "Ключ не подошёл." : "Сервер не отвечает.")
    } finally {
      setBusy(false)
    }
  }

  async function begin() {
    setBusy(true)
    setMessage("")
    try {
      const next = await request(token, "/api/setup/start", "POST")
      setStatus(next)
      setMessage(next.detail)
    } catch (error) {
      setMessage(errorText(error))
    } finally {
      setBusy(false)
    }
  }

  async function sendPassword(event: FormEvent) {
    event.preventDefault()
    setBusy(true)
    try {
      const next = await request(token, "/api/setup/password", "POST", { password })
      setPassword("")
      setStatus(next)
      setMessage(next.detail)
    } catch (error) {
      setMessage(errorText(error))
    } finally {
      setBusy(false)
    }
  }

  async function forgetKey() {
    setBusy(true)
    setMessage("")
    try {
      const response = await fetch("/api/setup/key/reset", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ confirm: true }),
        cache: "no-store",
      })
      const body = (await response.json()) as { detail?: string }
      if (!response.ok) {
        setConfirmForget(false)
        setMessage(body.detail || "Не получилось сбросить ключ.")
        return
      }
      sessionStorage.removeItem(TOKEN_KEY)
      setToken("")
      setFreshKey("")
      setStatus(null)
      setPassword("")
      setConfirmReset(false)
      setConfirmForget(false)
      setMode("create")
    } catch {
      setMessage("Сервер не отвечает.")
    } finally {
      setBusy(false)
    }
  }

  async function resetLogin() {
    setBusy(true)
    setConfirmReset(false)
    try {
      const next = await request(token, "/api/setup/reset", "POST")
      setStatus(next)
      setMessage("")
    } catch (error) {
      setMessage(errorText(error))
    } finally {
      setBusy(false)
    }
  }

  async function copyAddress() {
    await copyText(mcpAddress)
    setCopied(true)
    window.setTimeout(() => setCopied(false), 2000)
  }

  async function copyKey() {
    await copyText(freshKey || token)
    setKeyCopied(true)
    window.setTimeout(() => setKeyCopied(false), 2000)
  }

  const mcpAddress = typeof window === "undefined" ? "/mcp" : `${window.location.origin}/mcp`

  return (
    <main className="flex min-h-svh items-center justify-center bg-background p-6">
      <Card className="w-full max-w-md overflow-visible">
        <CardHeader>
          <CardTitle>Подключить Telegram</CardTitle>
          <CardDescription>
            {mode === "create" || mode === "reveal"
              ? "Сначала создай ключ и сохрани его. Он нужен, чтобы потом подключать ChatGPT, Cursor и другие клиенты."
              : "Код для входа в Telegram открывается только с сохранённым ключом."}
          </CardDescription>
        </CardHeader>
        <CardContent className="flex flex-col gap-4">
          {mode === "loading" ? (
            <div className="flex justify-center py-6">
              <LoaderCircle className="animate-spin" />
            </div>
          ) : null}
          {mode === "create" ? (
            <div className="flex flex-col gap-3">
              <Button type="button" className="w-full" disabled={busy} onClick={() => void generateKey()}>
                {busy ? <LoaderCircle className="animate-spin" /> : null}
                Создать ключ
              </Button>
              {message ? <p className="text-sm text-destructive">{message}</p> : null}
            </div>
          ) : null}
          {mode === "reveal" ? (
            <div className="flex flex-col gap-3">
              <Label htmlFor="fresh-key">Твой ключ</Label>
              <div className="flex items-start gap-2">
                <textarea
                  id="fresh-key"
                  readOnly
                  rows={3}
                  value={freshKey}
                  className="w-full resize-none rounded-lg border border-input bg-transparent px-2.5 py-2 font-mono text-xs break-all"
                />
                <Button type="button" variant="outline" onClick={() => void copyKey()} aria-label="Скопировать ключ">
                  {keyCopied ? <Check /> : <Copy />}
                </Button>
              </div>
              <p className="text-sm leading-relaxed text-muted-foreground">
                Сохрани его в менеджер паролей или заметку. Страница покажет ключ только сейчас.
              </p>
              <Button type="button" className="w-full" disabled={busy} onClick={() => void continueAfterSave()}>
                Я сохранил ключ
              </Button>
            </div>
          ) : null}
          {mode === "paste" ? (
            <>
              <KeyForm token={token} setToken={setToken} busy={busy} message={message} onSubmit={unlock} />
              <ForgetKey
                busy={busy}
                confirm={confirmForget}
                onAsk={() => setConfirmForget(true)}
                onForget={() => void forgetKey()}
              />
            </>
          ) : null}
          {mode === "app" ? (
            <>
            <SignedIn
              status={status}
              message={message}
              mcpAddress={mcpAddress}
              freshKey={freshKey}
              keyCopied={keyCopied}
              password={password}
              setPassword={setPassword}
              busy={busy}
              copied={copied}
              confirmReset={confirmReset}
              setConfirmReset={setConfirmReset}
              onBegin={() => void begin()}
              onPassword={sendPassword}
              onReset={() => void resetLogin()}
              onCopy={() => void copyAddress()}
              onCopyKey={() => void copyKey()}
            />
            <ForgetKey
              busy={busy}
              confirm={confirmForget}
              onAsk={() => setConfirmForget(true)}
              onForget={() => void forgetKey()}
            />
            </>
          ) : null}
        </CardContent>
      </Card>
    </main>
  )
}

function ForgetKey({
  busy,
  confirm,
  onAsk,
  onForget,
}: {
  busy: boolean
  confirm: boolean
  onAsk: () => void
  onForget: () => void
}) {
  if (confirm) {
    return (
      <div className="flex flex-col gap-2">
        <p className="text-sm leading-relaxed text-muted-foreground">
          Старый ключ перестанет работать. Сервер выйдет из Telegram, и вход начнётся заново.
        </p>
        <Button type="button" variant="destructive" className="w-full" disabled={busy} onClick={onForget}>
          {busy ? <LoaderCircle className="animate-spin" /> : null}
          Отключить Telegram и забыть ключ
        </Button>
      </div>
    )
  }
  return (
    <Button type="button" variant="ghost" className="w-full" disabled={busy} onClick={onAsk}>
      Сбросить ключ
    </Button>
  )
}

function KeyForm({
  token,
  setToken,
  busy,
  message,
  onSubmit,
}: {
  token: string
  setToken: (value: string) => void
  busy: boolean
  message: string
  onSubmit: (event: FormEvent) => void
}) {
  return (
    <form className="flex flex-col gap-3" onSubmit={onSubmit}>
      <div className="flex flex-col gap-2">
        <Label htmlFor="token">Секретный ключ</Label>
        <Input
          id="token"
          type="password"
          autoComplete="current-password"
          spellCheck={false}
          value={token}
          onChange={(event) => setToken(event.target.value)}
          placeholder="Сохранённый ключ"
          required
          minLength={16}
        />
      </div>
      <Button type="submit" disabled={busy} className="w-full">
        {busy ? <LoaderCircle className="animate-spin" /> : null}
        Открыть вход
      </Button>
      {message ? <p className="text-sm text-destructive">{message}</p> : null}
    </form>
  )
}

function SignedIn({
  status,
  message,
  mcpAddress,
  freshKey,
  keyCopied,
  password,
  setPassword,
  busy,
  copied,
  confirmReset,
  setConfirmReset,
  onBegin,
  onPassword,
  onReset,
  onCopy,
  onCopyKey,
}: {
  status: SetupStatus | null
  message: string
  mcpAddress: string
  freshKey: string
  keyCopied: boolean
  password: string
  setPassword: (value: string) => void
  busy: boolean
  copied: boolean
  confirmReset: boolean
  setConfirmReset: (value: boolean) => void
  onBegin: () => void
  onPassword: (event: FormEvent) => void
  onReset: () => void
  onCopy: () => void
  onCopyKey: () => void
}) {
  const state = status?.state ?? "idle"
  const savedKey = freshKey ? (
    <div className="flex flex-col gap-2">
      <Label htmlFor="saved-key">Ключ для клиентов</Label>
      <div className="flex items-start gap-2">
        <textarea
          id="saved-key"
          readOnly
          rows={3}
          value={freshKey}
          className="w-full resize-none rounded-lg border border-input bg-transparent px-2.5 py-2 font-mono text-xs break-all"
        />
        <Button type="button" variant="outline" onClick={onCopyKey} aria-label="Скопировать ключ">
          {keyCopied ? <Check /> : <Copy />}
        </Button>
      </div>
    </div>
  ) : null

  if (state === "connected") {
    return (
      <div className="flex flex-col gap-4" aria-live="polite">
        <p className="text-sm">Аккаунт подключён. Этот адрес вставляется в MCP-клиент.</p>
        <div className="flex gap-2">
          <Input readOnly value={mcpAddress} aria-label="Адрес MCP" />
          <Button type="button" variant="outline" onClick={onCopy} aria-label="Скопировать адрес">
            {copied ? <Check /> : <Copy />}
          </Button>
        </div>
        <p className="text-xs leading-relaxed text-muted-foreground">
          В клиенте укажи этот адрес и заголовок Authorization: Bearer с ключом, который ты сохранил.
        </p>
        {savedKey}
        {confirmReset ? (
          <Button type="button" variant="destructive" disabled={busy} onClick={onReset}>
            Отключить и войти заново
          </Button>
        ) : (
          <Button type="button" variant="ghost" onClick={() => setConfirmReset(true)}>
            Сменить аккаунт
          </Button>
        )}
      </div>
    )
  }

  if (state === "pending") {
    return (
      <div className="flex flex-col gap-4" aria-live="polite">
        <div className="w-full rounded-lg bg-white p-5">
          {status?.qr_svg ? (
            <div
              className="[&_svg]:block [&_svg]:h-auto [&_svg]:w-full"
              dangerouslySetInnerHTML={{ __html: status.qr_svg }}
            />
          ) : (
            <div className="flex aspect-square items-center justify-center">
              <LoaderCircle className="animate-spin" />
            </div>
          )}
        </div>
        <p className="sr-only">Код для входа в Telegram</p>
        <ol className="list-decimal space-y-1 pl-4 text-sm leading-relaxed text-muted-foreground">
          <li>Открой Telegram на телефоне</li>
          <li>Настройки → Устройства → Подключить устройство</li>
          <li>Наведи камеру на код</li>
        </ol>
        {message ? <p className="text-sm text-destructive">{message}</p> : null}
      </div>
    )
  }

  if (state === "password") {
    return (
      <form className="flex flex-col gap-3" onSubmit={onPassword}>
        <div className="flex flex-col gap-2">
          <Label htmlFor="password">Пароль двухфакторной защиты</Label>
          <Input
            id="password"
            type="password"
            autoComplete="current-password"
            value={password}
            onChange={(event) => setPassword(event.target.value)}
            required
          />
        </div>
        <Button type="submit" disabled={busy} className="w-full">
          Продолжить
        </Button>
        {message ? <p className="text-sm text-destructive">{message}</p> : null}
      </form>
    )
  }

  return (
    <div className="flex flex-col gap-3" aria-live="polite">
      <p className="text-sm text-muted-foreground">
        {state === "connecting"
          ? "Сохранённый вход ещё подключается. Если это не происходит, начни заново."
          : "Покажи код и подтверди его в уже открытом Telegram."}
      </p>
      <Button type="button" disabled={busy} className="w-full" onClick={onBegin}>
        {busy ? <LoaderCircle className="animate-spin" /> : null}
        Показать код
      </Button>
      {state === "connecting" ? (
        confirmReset ? (
          <Button type="button" variant="destructive" disabled={busy} onClick={onReset}>
            Забыть сохранённый вход
          </Button>
        ) : (
          <Button type="button" variant="ghost" onClick={() => setConfirmReset(true)}>
            Войти заново
          </Button>
        )
      ) : null}
      {message ? <p className="text-sm text-destructive">{message}</p> : null}
    </div>
  )
}

async function request(token: string, path: string, method = "GET", body?: object): Promise<SetupStatus> {
  const response = await fetch(path, {
    method,
    headers: {
      Authorization: `Bearer ${token}`,
      "Content-Type": "application/json",
    },
    body: body ? JSON.stringify(body) : undefined,
    cache: "no-store",
  })
  if (response.status === 401) throw new AuthRejected()
  const payload = (await response.json()) as SetupStatus & { error?: string }
  if (!response.ok) {
    throw new Error(payload.detail || payload.error || "Не получилось")
  }
  return payload
}

function errorText(error: unknown) {
  if (error instanceof AuthRejected) return "Ключ не подошёл."
  if (error instanceof Error && error.message) return error.message
  return "Сервер не отвечает."
}

async function copyText(value: string) {
  try {
    await navigator.clipboard.writeText(value)
  } catch {
    // The field stays selectable when the browser blocks the clipboard.
  }
}
