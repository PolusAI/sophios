cwlVersion: v1.2
class: ExpressionTool
requirements: [{ class: InlineJavascriptRequirement }]
inputs: { x: string }
outputs: { y: string }
expression: "${ return { y: inputs.x + '_ok' }; }"
