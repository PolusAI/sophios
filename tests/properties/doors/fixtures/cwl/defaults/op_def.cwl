cwlVersion: v1.2
class: ExpressionTool
requirements: [{class: InlineJavascriptRequirement}]
inputs:
  nulled: {type: File, default: null}
  tag: {type: string, default: hi}
outputs:
  out: {type: string}
expression: '${ return {out: (inputs.nulled === null ? "N" : "F") + ":" + inputs.tag}; }'
