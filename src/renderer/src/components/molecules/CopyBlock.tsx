import { ReactNode, useState } from 'react'
import { Check, Copy } from 'lucide-react'
import Block from '../atoms/Block'
import Header from '../atoms/Header'

interface CopyBlockProps {
  label?: string
  getText: () => string
  children: ReactNode
  compact?: boolean
}

export default function CopyBlock({ label, getText, children, compact = false }: CopyBlockProps) {
  const [copied, setCopied] = useState(false)

  const handleCopy = () => {
    navigator.clipboard.writeText(getText())
    setCopied(true)
    setTimeout(() => setCopied(false), 2000)
  }

  const iconSize = compact ? 12 : 14

  return (
    <Block variant="default" className={compact ? 'my-0 shadow-sm' : 'my-4 shadow-sm'}>
      <Header
        size={compact ? 'sm' : 'md'}
        label={<span className="text-text-tertiary">{label}</span>}
        right={
          <button onClick={handleCopy} className="flex items-center gap-1 text-text-tertiary hover:text-text-primary transition-colors">
            {copied ? <Check size={iconSize} className="text-green-400" /> : <Copy size={iconSize} />}
          </button>
        }
        className="bg-elevated"
      />
      <div>
        {children}
      </div>
    </Block>
  )
}
