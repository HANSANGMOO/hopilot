import CopyBlock from './CopyBlock'
import SyntaxCode from '../atoms/SyntaxCode'

interface CodeBlockProps {
  code: string
  language?: string
  label?: string
  compact?: boolean
}

export default function CodeBlock({ code, language = 'text', label, compact = false }: CodeBlockProps) {
  return (
    <CopyBlock label={label ?? language} getText={() => code} compact={compact}>
      <SyntaxCode code={code} language={language} />
    </CopyBlock>
  )
}
