# Render the pinned Rails template with recorded events and check its Atom links.
require "builder"
require "digest"
require "json"
require "rexml/document"
require "uri"
require "fileutils"

class Object
  def present?
    !nil? && self != false && (!respond_to?(:empty?) || !empty?)
  end
end

class String
  def humanize
    tr("_", " ").capitalize
  end
end

class Feed
  ORIGIN = "http://127.0.0.1:3777"

  def initialize(event, snapshot, template)
    @feed_filter = {kind: event.fetch("kind"), snapshot: snapshot}
    @observations = [event]
    xml = Builder::XmlMarkup.new(indent: 2)
    eval(template, binding, "observations.atom.builder")
    @body = xml.target!
  end

  attr_reader :body

  def observations_url(format: nil, **filters)
    suffix = format ? ".#{format}" : ""
    "#{ORIGIN}/observations#{suffix}?#{URI.encode_www_form(filters)}"
  end

  def package_release_url(uuid:, registry:, version:, tree:)
    "#{ORIGIN}/releases/#{uuid}/#{registry}/#{version}?#{URI.encode_www_form(tree: tree)}"
  end

  def archive_observation_label(method)
    raise "Unexpected release method" unless method == "verified_exact_tree"

    "Verified release source tree"
  end
end

inputs = ARGV.fetch(0)
template = File.binread(File.join(inputs, "observations.atom.builder")).force_encoding("UTF-8")
blob = Digest::SHA1.hexdigest("blob #{template.bytesize}\0" + template)
raise "Wrong Rails view" unless blob == "d88700fbfeb705aee4b1d9e955b8396100be32b0"

body = File.binread(File.join(inputs, "events.json"))
snapshot = Digest::SHA256.hexdigest(body)
out = File.join("/srv/jobs", ENV.fetch("SLURM_JOB_ID"), "outputs")
FileUtils.mkdir_p(out)
rows = JSON.parse(body).map do |event|
  kind = event.fetch("kind")
  atom = Feed.new(event, snapshot, template).body
  doc = REXML::Document.new(atom)
  entries = doc.root.get_elements("entry")
  raise "Wrong entry count" unless entries.size == 1

  entry = entries.first
  path = "/releases/#{event.fetch('uuid')}/#{event.fetch('registry')}/#{event.fetch('version')}"
  href = entry.elements["link"].attributes["href"]
  uri = URI(href)
  raise "Wrong exact release URL" unless uri.path == path && uri.query == "tree=#{event.fetch('tree')}"
  related = entry.elements["link[@rel='related']"].attributes["href"]
  raise "Wrong source URL" unless related == event.fetch("source")
  raise "Wrong timestamp" unless entry.elements["updated"].text == event.fetch("observed_at")

  id = entry.elements["id"].text
  if kind == "runtime_regression"
    raise "Missing receipt IDs" unless id.end_with?(":#{event.fetch('receipt_sha256')}:#{event.fetch('baseline_receipt_sha256')}")
    raise "Wrong regression summary" unless entry.elements["summary"].text == event.fetch("summary")
  end
  File.write(File.join(out, "#{kind}.atom"), atom)
  {kind: kind, href: href, related: related, entry_id: id, atom_sha256: Digest::SHA256.hexdigest(atom)}
end
File.write(File.join(out, "atom-proof.json"), JSON.pretty_generate({template_blob: blob, event_sha256: snapshot, rows: rows}) + "\n")
