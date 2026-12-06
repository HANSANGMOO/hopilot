import { HTMLAttributes, ReactNode } from 'react'

interface HeaderProps extends HTMLAttributes<HTMLDivElement> {
  label: ReactNode
  right?: ReactNode
  size?: 'sm' | 'md'
}

export default function Header({ label, right, size = 'md', className, ...props }: HeaderProps) {
  const paddingClass = size === 'sm' ? 'px-3 py-1' : 'px-4 py-2.5'
  const textClass = size === 'sm' ? 'text-xs' : 'text-sm'

  return (
    <div className={`flex items-center justify-between ${paddingClass} ${className ?? ''}`} {...props}>
      <span className={textClass}>{label}</span>
      {right && <span className="shrink-0">{right}</span>}
    </div>
  )
}
