import CodeBlock from './CodeBlock'

interface CodeToolContentProps {
  args: object
  output: string
}

interface ParsedOutput {
  stdout?: string
  stderr?: string
  error?: string
  kernelState?: string
  plain: string
}

const SECTION_RE =
  /(?:^|\n\n)--- (Stdout|Stderr|Error|Kernel State) ---\n([\s\S]*?)(?=\n\n--- (?:Stdout|Stderr|Error|Kernel State) ---\n|$)/g

function parseOutput(output: string): ParsedOutput {
  const parsed: ParsedOutput = { plain: output }
  for (const match of output.matchAll(SECTION_RE)) {
    const [, header, body] = match
    const content = body.trim()
    if (!content) continue
    if (header === 'Stdout') parsed.stdout = content
    else if (header === 'Stderr') parsed.stderr = content
    else if (header === 'Error') parsed.error = content
    else if (header === 'Kernel State') parsed.kernelState = content
  }
  return parsed
}

export default function CodeToolContent({ args, output }: CodeToolContentProps) {
  const a = args as { code?: string; reset?: boolean }
  const { stdout, stderr, error, kernelState, plain } = parseOutput(output)
  const hasStructured =
    stdout !== undefined ||
    stderr !== undefined ||
    error !== undefined ||
    kernelState !== undefined

  return (
    <div className="flex flex-col gap-2 pt-1">
      {a.code && (
        <CodeBlock
          code={a.code}
          language="python"
          label={a.reset ? 'Input (reset)' : 'Input'}
          compact
        />
      )}
      {output && (hasStructured ? (
        <>
          {stdout && <CodeBlock code={stdout} language="text" label="stdout" compact />}
          {stderr && <CodeBlock code={stderr} language="text" label="stderr" compact />}
          {error && <CodeBlock code={error} language="text" label="error" compact />}
          {kernelState && (
            <CodeBlock code={kernelState} language="text" label="Kernel State" compact />
          )}
        </>
      ) : (
        <CodeBlock code={plain} language="text" label="Output" compact />
      ))}
    </div>
  )
}
