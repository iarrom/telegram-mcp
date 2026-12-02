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
  const [authorized, setAuthorized] = useState(false)
  const [status, setStatus] = useState<SetupStatus | null>(null)
  const [password, setPassword] = useState("")
  const [busy, setBusy] = useState(false)
  const [message, setMessage] = useState("")
  const [confirmReset, setConfirmReset] = useState(false)
  const [copied, setCopied] = useState(false)

  const loadStatus = useCallback(async (secret: string) => {
    const next = await request(secret, "/api/setup/status")
    setStatus(next)
    setAuthorized(true)
    setMessage(next.detail)
    return next
  }, [])

  useEffect(() => {
    const saved = sessionStorage.getItem(TOKEN_KEY) ?? ""
    if (!saved) return
    setToken(saved)
    void loadStatus(saved).catch((error: unknown) => {
      if (error instanceof AuthRejected) {
        sessionStorage.removeItem(TOKEN_KEY)
        setAuthorized(false)
        setMessage("Ключ не подошёл. Вставь MCP_AUTH_TOKEN из Railway.")
      }
    })
  }, [loadStatus])

  useEffect(() => {
    if (!authorized || !token) return
    if (!status) return
    if (!["pending", "password", "connecting"].includes(status.state)) return
    const timer = window.setInterval(() => {
      void loadStatus(token).catch(() => {
        setMessage("Сервер не отвечает.")
      })
    }, 2000)
    return () => window.clearInterval(timer)
  }, [authorized, loadStatus, status, token])

  async function unlock(event: FormEvent) {
    event.preventDefault()
    const secret = token.trim()
    setBusy(true)
    setMessage("")
    try {
      await loadStatus(secret)
      sessionStorage.setItem(TOKEN_KEY, secret)
    } catch (error) {
      setAuthorized(false)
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
    const address = `${window.location.origin}/mcp`
    await navigator.clipboard.writeText(address)
    setCopied(true)
    window.setTimeout(() => setCopied(false), 2000)
  }

  const mcpAddress = typeof window === "undefined" ? "/mcp" : `${window.location.origin}/mcp`

  return (
    <main className="flex min-h-svh items-center justify-center bg-background p-6">
      <Card className="w-full max-w-md">
        <CardHeader>
          <CardTitle>Подключить Telegram</CardTitle>
          <CardDescription>
            Код для входа появляется только после секретного ключа. Сканирует его тот аккаунт, который
            будет работать с сервером.
          </CardDescription>
        </CardHeader>
        <CardContent className="flex flex-col gap-4">
          {authorized ? <SignedIn status={status} message={message} mcpAddress={mcpAddress} password={password} setPassword={setPassword} busy={busy} copied={copied} confirmReset={confirmReset} setConfirmReset={setConfirmReset} onBegin={() => void begin()} onPassword={sendPassword} onReset={() => void resetLogin()} onCopy={() => void copyAddress()} /> : <KeyForm token={token} setToken={setToken} busy={busy} message={message} onSubmit={unlock} />}
        </CardContent>
      </Card>
    </main>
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
          placeholder="MCP_AUTH_TOKEN"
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
}: {
  status: SetupStatus | null
  message: string
  mcpAddress: string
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
}) {
  const state = status?.state ?? "idle"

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
          В клиенте добавь заголовок Authorization: Bearer и тот же ключ, которым ты открыл эту страницу.
        </p>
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
        <div className="mx-auto w-56 rounded-xl bg-white p-3">
          {status?.qr_svg ? (
            <div
              className="[&_svg]:h-auto [&_svg]:w-full"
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
