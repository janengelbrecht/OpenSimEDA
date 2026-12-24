<Qucs Schematic 25.1.2>
<Properties>
  <View=0,0,1600,1000,1,0,0>
  <Grid=10,10,1>
</Properties>
<Symbol>
  <.ID 85 30 SUB>
  <Rectangle -60 -30 120 60 #000080 2 1 #c0c0c0 1 0>
  <Text -9 -47 8 #000000 0 "OPA">
  <Line -60 -10 -20 0 #000080 2 1>
  <Text -56 -17 8 #000000 0 "plus">
  <Line -60 10 -20 0 #000080 2 1>
  <Text -56 3 8 #000000 0 "minus">
  <Line 60 -10 20 0 #000080 2 1>
  <Text 38 -17 8 #000000 0 "out">
  <.PortSym -80 -10 1 0>
  <.PortSym -80 10 2 0>
  <.PortSym 80 -10 3 0>
</Symbol>
<Components>
  <SPICE X1 1 300 0 20 -26 0 0 "05_inverting_amplifier_X1.cir" 1 "_netp1,_netp2,_netp3" 0 "yes" 0 "none" 0 "" 0>
  <Port P1 1 0 60 20 -26 0 0 "1" 1 "analog" 0>
  <Port P2 1 0 120 20 -26 0 0 "2" 1 "analog" 0>
  <Port P3 1 0 180 20 -26 0 0 "3" 1 "analog" 0>
</Components>
<Wires>
  <0 60 0 60 "p1" 10 30 0 "">
  <270 -30 270 -30 "p1" 280 -60 0 "">
  <0 120 0 120 "p2" 10 90 0 "">
  <330 -30 330 -30 "p2" 340 -60 0 "">
  <0 180 0 180 "p3" 10 150 0 "">
  <270 30 270 30 "p3" 280 0 0 "">
</Wires>
<Diagrams>
</Diagrams>
<Paintings>
</Paintings>
